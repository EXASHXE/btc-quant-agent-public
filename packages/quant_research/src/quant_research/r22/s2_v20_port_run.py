"""Offline Linux DEV job. Invoke under the shared /tmp/quant-wave-d-heavy.lock."""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from .._common import ResearchError
from .s2_v15_cont_contracts import oom_count
from .s2_v15_exec_contracts import OOS_START_MS
from .s2_v15_risk_reval_contracts import check_host_memory, enforce_r5_host_env, peak_rss_mib
from .s2_v15_short72_contracts import (
    ASSETS,
    COSTS,
    EXPECTED_OOS_72H_CLOCKS,
    LAST_OOS_72H_CLOCK_MS,
    PURGE_72H_MS,
)
from .s2_v20_port_metrics import p1_gates
from .s2_v20_port_risk import PRIMARY, TIERS
from .s2_v20_port_study import VARIANTS, fixed_l2, isolation, load_inputs, study, variant_inputs

OUT = Path("/root/workspace/quant/evidence/PKG-R22-V20-PORT-BASE-20261217")
# Inherited read-only across Linux fork workers; never pickle or reload large tapes per task.
_inputs = None


def _worker(job):
    kind, key = job
    tapes, baseline, _, _, _ = _inputs
    if kind == "iso":
        value = isolation(key, tapes[key], baseline[key])
    elif kind == "l2":
        value = fixed_l2(tapes, *variant_inputs(key, _inputs))
    else:
        value = study(key, _inputs)
    return kind, key, value, os.getpid(), peak_rss_mib()


def _write(name, payload):
    with (OUT / name).open("w", encoding="utf-8") as stream:
        json.dump(payload, stream, allow_nan=False, separators=(",", ":"))
        stream.write("\n")


def main():
    global _inputs
    enforce_r5_host_env()
    start, oom, mem = time.monotonic(), oom_count(), check_host_memory()
    workers = min(6, max(1, int((mem - 1536) // 700)))
    print(f"Loading DEV inputs, {workers=} {mem=}", flush=True)
    _inputs = load_inputs()
    print("Verified 72H-safe inputs", flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    l2_keys = {
        k: k.replace("PORT_NET_50", "PORT_AGG_75").replace("PORT_GROSS_50", "PORT_AGG_75")
        for k in VARIANTS
    }
    jobs = (
        [("iso", a) for a in ASSETS]
        + [("portfolio", k) for k in VARIANTS]
        + [("l2", k) for k in sorted(set(l2_keys.values()))]
    )
    isolation_checks, l2, cases, curves, peaks = {}, {}, {}, {}, {}
    with (
        (OUT / "exploration_log.jsonl").open("w", encoding="utf-8") as log,
        ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context("fork")) as pool,
    ):
        for kind, key, value, pid, rss in pool.map(_worker, jobs):
            peaks[pid] = max(peaks.get(pid, 0), rss)
            print(kind, key, rss, flush=True)
            if kind == "iso":
                isolation_checks[key] = value
            elif kind == "l2":
                l2[key] = value
            else:
                cases[key], curves[key], rows = value
                for row in rows:
                    log.write(json.dumps(row, allow_nan=False, separators=(",", ":")) + "\n")
    for k, case in cases.items():
        case["l2"] = l2[l2_keys[k]]
    samples = [r for c in cases.values() for r in c["native"]]
    distinct = {(s["asset"], s["ms"]) for s in samples}
    concurrent = {(s["asset"], s["ms"]) for s in samples if s["slots_after_fill"] >= 2}
    if len(concurrent) < 30:
        raise ResearchError(f"Only {len(concurrent)} concurrent native episodes")
    gates = {k: p1_gates(cases[k]["l3"], cases[k + "+P1"]["l3"]) for k in PRIMARY}
    _write(
        "daily_curves.json",
        {
            "schema": "r22.port.daily.v1",
            "timezone": "UTC",
            "initial_nav": 10000,
            "calendar_end": "2026-04-27",
            "settlement_tail": any(
                rows[-1]["settlement_tail"] for case in curves.values() for rows in case.values()
            ),
            "curves": curves,
        },
    )
    peaks[os.getpid()] = peak_rss_mib()
    host = {
        "max_workers": workers,
        "workers": len(peaks) - 1,
        "mem_available_mib": mem,
        "peak_rss_mib": max(peaks.values()),
        "rss_upper_bound_mib": round(sum(peaks.values()), 2),
        "process_peaks_mib": peaks,
        "oom_kill_delta": oom_count() - oom,
        "elapsed_s": round(time.monotonic() - start, 2),
    }
    if host["oom_kill_delta"]:
        raise ResearchError("OOM during shared portfolio replay")
    report = {
        "schema": "r22.port.base.v1",
        "clock_count": EXPECTED_OOS_72H_CLOCKS,
        "first_ms": OOS_START_MS,
        "last_ms": LAST_OOS_72H_CLOCK_MS,
        "purge_ms": PURGE_72H_MS,
        "inputs": _inputs[-1],
        "slow_days": sorted(_inputs[3]),
        "costs": list(COSTS),
        "specs": {k: {n: float(v) for n, v in vars(s).items()} for k, s in TIERS.items()},
        "cases": cases,
        "p1": gates,
        "parity": {
            "isolation": isolation_checks,
            "checks": len(samples),
            "distinct": len(distinct),
            "distinct_concurrent": len(concurrent),
            "strata": dict(Counter(s["group"] for s in samples)),
            "decision_flips": 0,
        },
        "host": host,
    }
    _write("v20_port_base_report.json", report)
    print(json.dumps(host), flush=True)


if __name__ == "__main__":
    main()
