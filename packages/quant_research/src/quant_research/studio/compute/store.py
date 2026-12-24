"""Separate hypothesis, scenario and execution identities. Checkpoints are write-once directories."""

import hashlib
import json
import os
import platform
import subprocess
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa

from ...step4.dev_loader import canonical_schema_registry_digest, get_manifest_digest
from ..data import sha256_json
from ..data.market import active_panel_sha, file_hash
from ..engine.replay import TABLES

VERSION = "studio-1-r3.2"
PREVIOUS_VERSION = "studio-1-r3.1"


def atomic(path, obj):
    data = json.dumps(obj, allow_nan=False, sort_keys=True, separators=(",", ":"))
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def read(path):
    if path.is_symlink():
        raise ValueError("linked evidence")
    return json.loads(path.read_text())


def _dirty_patch_sha256(root: Path) -> str | None:
    """Include staged and unstaged changes, plus non-ignored untracked file content."""
    patch = subprocess.check_output(
        ["git", "diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-renames", "HEAD", "--"],
        cwd=root,
    )
    paths = subprocess.check_output(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=root
    )
    if not patch and not paths:
        return None
    digest = hashlib.sha256(patch)
    for name in sorted(paths.split(b"\0")[:-1]):
        path = root / os.fsdecode(name)
        if path.is_symlink():
            content = b"link:" + os.fsencode(os.readlink(path))
        elif path.is_file():
            content = f"{path.stat().st_mode:o}:{file_hash(path)}".encode()
        else:
            raise ValueError(f"Unsupported untracked path: {path}")
        digest.update(b"\0" + name + b"\0" + content)
    return digest.hexdigest()


def provenance():
    src = Path(__file__).resolve().parents[2]
    root = subprocess.check_output(
        ["git", "rev-parse", "--show-toplevel"], cwd=src, text=True
    ).strip()
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=src, text=True).strip()
    return {
        "code": sha,
        "dirty_patch_sha256": _dirty_patch_sha256(Path(root)),
        "engine": VERSION,
        "runtime": [platform.python_version(), np.__version__, pd.__version__, pa.__version__],
        "data": [get_manifest_digest(), canonical_schema_registry_digest(), active_panel_sha()],
    }


def identity(spec, prov):
    strategy = {
        k: spec.get(k, default)
        for k, default in (("strategy", "template"), ("clock", "1h"), ("params", {}), ("feeds", []))
    }
    sid = sha256_json(strategy)
    scenario = {k: v for k, v in spec.items() if k not in ("run_id", "rss_mib", "hypothesis")}
    scenario.update(strategy)
    for k, default in (("cost", 10.0), ("funding", 1.0), ("shift", 0)):
        scenario[k] = float(scenario.get(k, default))
    if "capital" in scenario:
        scenario["capital"] = float(scenario["capital"])
    eid = sha256_json([sid, scenario, prov["data"]])
    # Clean trees retain the execution IDs of plans sealed before patch provenance.
    if prov.get("dirty_patch_sha256") is None:
        prov = {k: v for k, v in prov.items() if k != "dirty_patch_sha256"}
    return {
        "strategy_id": sid,
        "experiment_id": eid,
        "execution_id": sha256_json([eid, prov, spec.get("run_id")]),
        "trial_id": sha256_json([sid, spec.get("hypothesis"), spec.get("symbols")]),
    }


SUMMARY_FIELDS = {
    "account_be_bp_side",
    "account_mode",
    "by_sleeve_net_pnl_usdt",
    "capital_role",
    "engine_version",
    "fees_usdt",
    "final_cash_usdt",
    "final_equity_usdt",
    "funding_usdt",
    "initial_capital_usdt",
    "liquidation_or_safety_breached",
    "max_adverse_dd_pct",
    "max_adverse_dd_usdt",
    "max_peak_dd_pct",
    "min_adverse_equity_usdt",
    "min_maint_headroom_usdt",
    "n_fills",
    "n_funding_events",
    "n_intents",
    "n_rejections",
    "n_settlements",
    "n_violations",
    "net_pct",
    "net_pnl_usdt",
    "peak_init_margin_usdt",
    "peak_leverage",
    "realized_price_pnl_usdt",
    "settlement_pnl_usdt",
    "terminal_status",
    "total_price_pnl_usdt",
    "turnover_usdt",
    "unrealized_price_pnl_usdt",
}
RECONCILIATION_FIELDS = {
    "cash_err_usdt",
    "episode_err_usdt",
    "equity_err_usdt",
    "hourly_mtm_err_usdt",
    "inventory_err_units",
    "max_err_usdt",
    "reconciled",
    "sleeve_err_usdt",
    "tolerance_usdt",
}


def validate(spec, result, artifacts, *, version=VERSION):
    stage = spec["stage"]
    expected = set()
    if stage.startswith("L3"):
        arms = spec.get("stress_arm") or ("EGOX" if stage == "L3_audit" else spec.get("arms", "EX"))
        if set(result) != {"accounts", "bridge"} or set(result["accounts"]) != set(arms):
            raise ValueError("account schema")
        if arms == "EGOX":
            if set(result["bridge"] or {}) != {
                "omission_usdt",
                "rounding_usdt",
                "state_feedback_usdt",
                "total_usdt",
                "attribution_status",
            }:
                raise ValueError("missing bridge")
        elif result["bridge"] is not None:
            raise ValueError("unexpected bridge")
        summary_fields = SUMMARY_FIELDS
        risk_fields = {"max_drawdown", "max_peak_dd_pct", "peak", "rows"}
        if version == PREVIOUS_VERSION:
            summary_fields = summary_fields - {"max_peak_dd_pct"}
            risk_fields.remove("max_peak_dd_pct")
        for k, arm in result["accounts"].items():
            if (
                set(arm)
                != {
                    "summary",
                    "risk",
                    "verdict",
                    "valid",
                    "reconciliation",
                    "daily",
                    "weekly",
                    "conditional_dsr",
                    "trials",
                    "block_mean_p05_p95",
                }
                or set(arm["summary"]) != summary_fields
                or set(arm["risk"]) != risk_fields
                or set(arm["reconciliation"]) != RECONCILIATION_FIELDS
            ):
                raise ValueError("incomplete result")
            expected.update(f"{k}_{table}.parquet" for table in TABLES)
            if spec.get("exit_pairs") and k in "EX":
                expected.add(f"{k}_exits.parquet")
    elif stage == "L2_shift_left":
        if set(result) != {
            "valid",
            "failures",
            "executability",
            "turnover",
            "net",
            "cost_headroom_bp",
        }:
            raise ValueError("screen schema")
    elif stage != "L1_vector" or set(result) != {"ic", "observations", "conditional_payoff"}:
        raise ValueError("scan schema")
    if set(artifacts) != expected:
        raise ValueError("artifact schema")


def seal(path, spec, ids, result):
    artifacts = {p.name: file_hash(p) for p in sorted(path.glob("*.parquet"))}
    validate(spec, result, artifacts)
    payload = {
        "schema": VERSION,
        "ids": ids,
        "spec": spec,
        "result": result,
        "artifacts": artifacts,
    }
    atomic(path / "result.json", payload)
    atomic(path / "receipt.json", sha256_json(payload))


def verified_result(path, spec, ids):
    if path.is_symlink():
        raise ValueError("unsafe checkpoint")
    doc = read(path / "result.json")
    if (
        set(doc) != {"schema", "ids", "spec", "result", "artifacts"}
        or doc["schema"] not in (VERSION, PREVIOUS_VERSION)
        or doc["ids"] != ids
        or doc["spec"] != spec
        or sha256_json(doc) != read(path / "receipt.json")
    ):
        raise ValueError("checkpoint payload drift")
    validate(spec, doc["result"], doc["artifacts"], version=doc["schema"])
    return doc


def verify(path, spec, ids):
    doc = verified_result(path, spec, ids)
    for name, digest in doc["artifacts"].items():
        p = path / name
        if p.is_symlink() or file_hash(p) != digest:
            raise ValueError("artifact drift")
    return doc
