"""Local Studio controller. Every output is a fresh, independently replayable directory."""

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

from ...step4.compute_gate import build_pinned_env
from ..compute.runner import run
from ..compute.store import atomic, identity, provenance, read, verified_result, verify
from ..data.market import admit
from ..engine.capital import CAPITAL_ROLES, DEFAULT_CAPITALS, expand
from ..engine.evaluate import STAGES
from ..sdk.reference import CATALOG


def catalog():
    return {"strategies": [*CATALOG, "template"], "stages": STAGES, "capital_roles": CAPITAL_ROLES}


def status(output):
    return read(Path(output) / "status.json")


def cancel(output):
    root = Path(output)
    if status(root)["state"] in ("queued", "waiting", "running"):
        (root / "cancel").touch()
    return status(root)


def batch(
    specs,
    output,
    *,
    workers=1,
    cache=None,
    reference_root=None,
    async_=False,
    parent=None,
    capitals=DEFAULT_CAPITALS,
):
    specs = json.loads(json.dumps(list(expand(specs, capitals)), allow_nan=False))
    if not specs or not 1 <= workers <= 6:
        raise ValueError("provide jobs and 1–6 workers")
    for spec in specs:
        if "params" not in spec:
            spec["params"] = {}
        for key, default in (("cost", 10.0), ("funding", 1.0), ("shift", 0)):
            spec.setdefault(key, default)
        spec.setdefault("clock", "1h")
        spec.setdefault("strategy", "template")
        if spec["stage"] not in STAGES or set(spec) - {
            "stage",
            "symbols",
            "window",
            "clock",
            "strategy",
            "params",
            "capitals",
            "feeds",
            "run_id",
            "cost",
            "capital",
            "funding",
            "shift",
            "arms",
            "stress_arm",
            "exit_pairs",
            "trials",
            "hypothesis",
            "rss_mib",
        }:
            raise ValueError("invalid experiment specification")
        admit(spec.get("symbols", ["BTCUSDT"]), spec["window"], cache)
    root = Path(output).absolute()
    plan = {
        "specs": specs,
        "provenance": provenance(),
        "workers": workers,
        "cache": str(Path(cache).absolute()) if cache else str(root / "cache"),
        "reference_root": str(Path(reference_root).absolute()) if reference_root else None,
    }
    if parent:
        parent = Path(parent).resolve()
        if (
            root.resolve().is_relative_to(parent)
            or plan["provenance"] != read(parent / "plan.json")["provenance"]
        ):
            raise ValueError("resume needs separate output and matching provenance")
    root.mkdir(parents=True, exist_ok=False)
    if parent:
        plan["parent"] = str(parent)
    atomic(root / "plan.json", plan)
    receipt = {
        "job_id": uuid.uuid4().hex,
        "status_path": str(root / "status.json"),
        "output_dir": str(root),
    }
    atomic(
        root / "status.json",
        dict(receipt, state="queued", completed=0, reused=0, failures=0, sigkill=0, peak_workers=0),
    )
    if not async_:
        return run(root)
    env = build_pinned_env(1)
    env.update(TRADE_MODE="DISABLED", TRADE_API_KEY="NOT_CONFIGURED")
    env["PYTHONPATH"] = os.pathsep.join(
        [str(Path(__file__).resolve().parents[3]), env.get("PYTHONPATH", "")]
    )
    with (root / "worker.log").open("w") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "quant_research.studio", "_worker", str(root)],
            start_new_session=True,
            stdout=log,
            stderr=log,
            stdin=subprocess.DEVNULL,
            env=env,
        )
    return dict(receipt, pid=proc.pid)


def submit(spec, output, **kw):
    return batch([spec], output, **kw)


def resume(source, output, *, async_=False):
    p = read(Path(source) / "plan.json")
    return batch(
        p["specs"],
        output,
        workers=p["workers"],
        reference_root=p["reference_root"],
        parent=source,
        async_=async_,
    )


def compare(output, *, details=False):
    root = Path(output)
    p = read(root / "plan.json")
    rows = []
    for spec in p["specs"]:
        ids = identity(spec, p["provenance"])
        path = root / ids["execution_id"]
        doc = verified_result(path, spec, ids)
        result = doc["result"]
        row = {
            "id": ids["experiment_id"],
            "run": spec.get("run_id", spec.get("strategy", "template")),
            "net": result.get("net", result.get("ic")),
            "valid": result.get("valid", True),
        }
        if "executability" in result:
            row["capital_roles"] = {k: v["role"] for k, v in result["executability"].items()}
        if "accounts" in result:
            row["capital"] = spec["capital"]
            row["role"] = CAPITAL_ROLES.get(spec["capital"], "custom")
            row["net"] = {k: v["summary"]["net_pnl_usdt"] for k, v in result["accounts"].items()}
            row["valid"] = all(v["valid"] for v in result["accounts"].values())
        if details:
            row["path"] = str(path / "result.json")
        rows.append(row)
    return rows


def replay(source, output=None, *, async_=False, details=False):
    root = Path(source)
    p = read(root / "plan.json")
    for spec in p["specs"]:
        ids = identity(spec, p["provenance"])
        verify(root / ids["execution_id"], spec, ids)
    if output:
        return batch(
            p["specs"],
            output,
            workers=p["workers"],
            reference_root=p["reference_root"],
            async_=async_,
        )
    return {
        "verified": len(p["specs"]),
        "output_dir": str(root),
        "rows": compare(root, details=True) if details else None,
    }


def run_strategy(
    strategy,
    *,
    symbols,
    window,
    stage="L3_fast",
    capitals=DEFAULT_CAPITALS,
    cost=10.0,
    cache=None,
    output=None,
    feeds=(),
):
    """Evaluate a local SDK object. Callables stay in this Python process."""
    from ...step4.compute_gate import tier2_heavy_exclusive
    from ..engine.evaluate import evaluate, market
    from ..sdk import SystemStrategy
    from ..sdk.portable import Portable

    if isinstance(strategy, Portable):
        strategy = SystemStrategy(strategy, decision_clock=strategy.clock, name=strategy.name)
    spec = {
        "stage": stage,
        "symbols": list(symbols),
        "window": list(window),
        "clock": strategy.decision_clock,
        "cost": cost,
        "run_id": strategy.name,
        "feeds": list(feeds),
    }
    if stage == "L3_audit" and output is None:
        raise ValueError("specify a fresh directory for audit traces")
    with tier2_heavy_exclusive(
        timeout_s=180, reserve_mib=1536, worker_budget_mib=700, max_workers_cap=6
    ):
        shared = market(spec, cache)
        if output:
            Path(output).mkdir(parents=True, exist_ok=False)
        results = {}
        for item in expand([spec], capitals):
            key = f"{item['capital']:g}" if "capital" in item else stage
            folder = Path(output) / key if output else None
            results[key] = evaluate(item, shared, folder, strategy)
        return results
