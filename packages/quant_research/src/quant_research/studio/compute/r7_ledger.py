"""Validated, append-only R7 JSONL records for screens and exact Studio runs."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..data import sha256_json
from ..sdk.swarm_r1 import SWARM_R1_CATALOG, normalize_swarm_r1_params
from ..sdk.swarm_r2 import SWARM_R2_CATALOG, normalize_swarm_r2_params
from ..sdk.swarm_r2b import SWARM_R2B_CATALOG, normalize_swarm_r2b_params


def _digest(value: Any, field: str, length: int = 64) -> None:
    if not isinstance(value, str) or not re.fullmatch(rf"[0-9a-fA-F]{{{length}}}", value):
        raise ValueError(f"{field} requires {length} hex digits")


def _series_frame_digest(df: pd.DataFrame) -> dict[str, Any]:
    """Build a canonical, deterministic digest payload for one exogenous DataFrame."""
    col_digests: list[dict[str, Any]] = []
    for col in df.columns:
        arr = df[col].to_numpy()
        h = hashlib.sha256()
        if np.issubdtype(arr.dtype, np.floating):
            vals = np.asarray(arr, dtype="<f8")
            # Normalize -0.0 and NaN payloads so equivalent floats hash identically.
            vals = np.where(vals == 0.0, 0.0, vals)
            vals = np.where(np.isnan(vals), np.nan, vals)
            h.update(vals.tobytes())
        elif np.issubdtype(arr.dtype, np.bool_):
            h.update(np.asarray(arr, dtype="?").tobytes())
        elif np.issubdtype(arr.dtype, np.signedinteger):
            h.update(np.asarray(arr, dtype="<i8").tobytes())
        elif np.issubdtype(arr.dtype, np.unsignedinteger):
            h.update(np.asarray(arr, dtype="<u8").tobytes())
        else:
            canon = [None if pd.isna(x) else str(x) for x in df[col].tolist()]
            h.update(json.dumps(canon, separators=(",", ":"), ensure_ascii=True).encode("utf-8"))
        col_digests.append(
            {
                "name": str(col),
                "dtype": str(df[col].dtype),
                "sha256": h.hexdigest(),
            }
        )
    return {
        "rows": int(df.shape[0]),
        "cols": col_digests,
    }


def exogenous_data_sha256(exogenous_data: dict[str, pd.DataFrame]) -> str:
    """Compute canonical SHA-256 content identity for an injected exogenous_data bundle."""
    if not isinstance(exogenous_data, dict) or any(
        not isinstance(k, str) or not isinstance(v, pd.DataFrame)
        for k, v in exogenous_data.items()
    ):
        raise ValueError("exogenous_data must map series names to DataFrames")
    payload = {name: _series_frame_digest(exogenous_data[name]) for name in sorted(exogenous_data)}
    return sha256_json(payload)


def _collect_exogenous_digests(
    params: dict[str, Any],
    prefix: str = "root",
    *,
    enclosing_non_null: bool = False,
) -> dict[str, str]:
    found: dict[str, str] = {}
    if not isinstance(params, dict):
        return found
    exog = params.get("exogenous_data")
    if "exogenous_data" in params and exog is None and enclosing_non_null:
        raise ValueError(
            f"{prefix} explicitly sets exogenous_data=None while an enclosing scope provides "
            "non-null exogenous_data"
        )
    if exog is not None:
        found[prefix] = exogenous_data_sha256(exog)
    child_enclosing = enclosing_non_null or (exog is not None)
    comps = params.get("components")
    if isinstance(comps, (list, tuple)):
        for idx, comp in enumerate(comps):
            if isinstance(comp, dict) and isinstance(comp.get("params"), dict):
                sub_prefix = (
                    f"{prefix}.components[{idx}]" if prefix != "root" else f"components[{idx}]"
                )
                found.update(
                    _collect_exogenous_digests(
                        comp["params"], sub_prefix, enclosing_non_null=child_enclosing
                    )
                )
    return found


def _strip_exogenous_data(params: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in params.items() if k != "exogenous_data"}
    if isinstance(out.get("components"), list):
        out["components"] = [
            dict(comp, params=_strip_exogenous_data(comp["params"]))
            if isinstance(comp, dict) and isinstance(comp.get("params"), dict)
            else comp
            for comp in out["components"]
        ]
    return out


def _normalize_plugin_params(name: str, params: dict[str, Any]) -> dict[str, Any] | None:
    from ..sdk.reference import REGISTRY

    if not REGISTRY.contains(name):
        return None
    reg = REGISTRY.get(name)
    if reg.normalize_params is not None:
        return reg.normalize_params(name, params, for_ledger=True)
    return None


def validate_r7_record(record: dict) -> dict:
    """Return a canonical row. Only explicitly identified non-Studio screens may omit a plan."""
    if (
        not isinstance(record, dict)
        or "params" not in record
        or not isinstance(record["params"], dict)
    ):
        raise ValueError("R7 params must be an explicit dict")
    name, scope = record.get("strategy"), record.get("scope")
    if not isinstance(name, str) or not name.strip() or not scope:
        raise ValueError("R7 requires strategy and scope")
    _digest(record.get("git_head"), "git_head", 40)
    if "dirty_patch_sha256" not in record:
        raise ValueError("R7 requires dirty_patch_sha256 (null for a clean tree)")
    if record["dirty_patch_sha256"] is not None:
        _digest(record["dirty_patch_sha256"], "dirty_patch_sha256")
    plan = record.get("plan_sha256")
    if plan is not None or record.get("stage") not in ("screen", "STAGE_1_FAST_1H"):
        _digest(plan, "plan_sha256")

    raw_params = record["params"]
    exog_map = _collect_exogenous_digests(raw_params)
    if not exog_map:
        computed_exog_sha: str | None = None
    elif list(exog_map.keys()) == ["root"]:
        computed_exog_sha = exog_map["root"]
    else:
        computed_exog_sha = sha256_json(exog_map)

    supplied_exog_sha = record.get("exogenous_data_sha256")
    if supplied_exog_sha is not None:
        _digest(supplied_exog_sha, "exogenous_data_sha256")
        if computed_exog_sha is not None and supplied_exog_sha != computed_exog_sha:
            raise ValueError("R7 exogenous_data_sha256 mismatch")
        exog_sha: str | None = supplied_exog_sha
    else:
        exog_sha = computed_exog_sha

    params = raw_params
    if name in SWARM_R1_CATALOG:
        params = normalize_swarm_r1_params(name, params, for_ledger=True)
    elif name in SWARM_R2_CATALOG:
        params = normalize_swarm_r2_params(name, params, for_ledger=True)
    elif name in SWARM_R2B_CATALOG:
        params = normalize_swarm_r2b_params(name, params, for_ledger=True)
    else:
        plugin_norm = _normalize_plugin_params(name, params)
        params = plugin_norm if plugin_norm is not None else _strip_exogenous_data(params)

    key_payload: dict[str, Any] = {"strategy": name, "params": params, "scope": scope}
    if exog_sha is not None:
        key_payload["exogenous_data_sha256"] = exog_sha
    key = sha256_json(key_payload)
    if record.get("normalized_config_key", key) != key:
        raise ValueError("R7 normalized_config_key mismatch")
    if "normalized_params" in record and sha256_json(record["normalized_params"]) != sha256_json(
        params
    ):
        raise ValueError("R7 normalized_params mismatch")

    out = dict(
        record,
        params=params,
        normalized_params=params,
        normalized_config_key=key,
        plan_sha256=plan,
    )
    if exog_sha is not None or "exogenous_data_sha256" in record:
        out["exogenous_data_sha256"] = exog_sha
    return out


def append_r7_record(path: Path | str, record: dict) -> dict:
    """Validate and serialize the entire row before opening the ledger for append."""
    row = validate_r7_record(record)
    line = json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False)
    with Path(path).open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")
    return row
