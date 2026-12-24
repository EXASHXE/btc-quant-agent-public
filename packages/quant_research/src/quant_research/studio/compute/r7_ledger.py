"""Validated, append-only R7 JSONL records for screens and exact Studio runs."""

import json
import re
from pathlib import Path

from ..data import sha256_json
from ..sdk.swarm_r1 import SWARM_R1_CATALOG, normalize_swarm_r1_params
from ..sdk.swarm_r2 import SWARM_R2_CATALOG, normalize_swarm_r2_params
from ..sdk.swarm_r2b import SWARM_R2B_CATALOG, normalize_swarm_r2b_params


def _digest(value, field, length=64):
    if not isinstance(value, str) or not re.fullmatch(rf"[0-9a-fA-F]{{{length}}}", value):
        raise ValueError(f"{field} requires {length} hex digits")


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
    params = record["params"]
    if name in SWARM_R1_CATALOG:
        params = normalize_swarm_r1_params(name, params, for_ledger=True)
    elif name in SWARM_R2_CATALOG:
        params = normalize_swarm_r2_params(name, params, for_ledger=True)
    elif name in SWARM_R2B_CATALOG:
        params = normalize_swarm_r2b_params(name, params, for_ledger=True)
    key = sha256_json({"strategy": name, "params": params, "scope": scope})
    if record.get("normalized_config_key", key) != key:
        raise ValueError("R7 normalized_config_key mismatch")
    if "normalized_params" in record and sha256_json(record["normalized_params"]) != sha256_json(
        params
    ):
        raise ValueError("R7 normalized_params mismatch")
    return dict(
        record, params=params, normalized_params=params, normalized_config_key=key, plan_sha256=plan
    )


def append_r7_record(path: Path | str, record: dict) -> dict:
    """Validate and serialize the entire row before opening the ledger for append."""
    row = validate_r7_record(record)
    line = json.dumps(row, sort_keys=True, separators=(",", ":"), allow_nan=False)
    with Path(path).open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")
    return row
