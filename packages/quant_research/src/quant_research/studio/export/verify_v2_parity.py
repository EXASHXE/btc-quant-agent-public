"""Compare detached ABI decisions against the research account's filled position history."""

import argparse
import json
from dataclasses import replace
from pathlib import Path

from ...step4.compute_gate import tier2_heavy_exclusive
from ...step4.workbench.panel_store import CLOCK_MS
from ..compute.store import read
from ..data.market import file_hash
from ..engine.replay import prepare, replay
from ..sdk.portable import portable
from ..sdk.template import template
from . import export, isolated


def verify(
    output, strategy, quant_core_v2_path=None, window=(1672531200000, 1672963200000), **options
):
    strategy = replace(portable(strategy, **options), state={}, records=[], capture=True)
    root = Path(output)
    path = root / "candidate.py"
    manifest = read(root / "candidate_manifest.json")
    if file_hash(path) != manifest["artifact_sha256"]:
        raise ValueError("modified adapter")
    tape = prepare([strategy.symbol], window)
    results, _, _ = replay(
        tape,
        {
            "decide": strategy,
            "expose_frames": (strategy.clock,),
            "decision_timestamps_ms": range(*window, CLOCK_MS[strategy.clock]),
        },
        strategy.name,
        1000,
        arms="E",
    )
    intents = results["E"].intents
    expected = {
        r["time"]: r["target"]
        for r in strategy.records
        if r["target"] or (r["target"] == 0 and r["position"])
    }
    if len(intents) != len(expected):
        raise ValueError("research intent count drift")
    for order in intents.itertuples():
        bp = order.target_units * order.reference_price / 1000 * 10000
        if (
            order.decision_ms != order.release_ms
            or order.symbol != strategy.symbol
            or abs(bp - expected[order.decision_ms]) > 1e-11
        ):
            raise ValueError("research intent drift")
    report = isolated(path, quant_core_v2_path, strategy.records)
    if (
        not report["decisions"]
        or report["diffs"]
        or any(report[k] != v for k, v in manifest.items())
    ):
        raise ValueError(f"parity failure {report['diffs']}")
    return dict(
        report,
        engine_intents=len(intents),
        window=window,
        manifest_sha256=file_hash(root / "candidate_manifest.json"),
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output")
    parser.add_argument("--quant-core-v2-path")
    args = parser.parse_args()
    with tier2_heavy_exclusive(
        timeout_s=180, reserve_mib=1536, worker_budget_mib=700, max_workers_cap=6
    ):
        strategy = template()
        export(strategy, args.output, args.quant_core_v2_path)
        print(json.dumps(verify(args.output, strategy, args.quant_core_v2_path)))


if __name__ == "__main__":
    main()
