"""Gate J3-A. All data inputs are pinned, exposed DEV arrays or feature caches."""

import hashlib
import json
import os
import subprocess
import sys
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal as D
from pathlib import Path

J2 = "eb53757c330381f4001a8e2b3ce818fa8335e05dbfa4b4a20a4bf5021a98378b"
ROOT = Path(__file__).resolve().parents[3]
CASES = [("P", "ADVERSE_PROXY"), ("P", "BASE_PROXY"), ("ALPHA_01_ANY_HI_PLUS_04", "ADVERSE_PROXY")]


def ms(date):
    return int(datetime.fromisoformat(date).replace(tzinfo=UTC).timestamp()) * 1000


def verify(path, digest):
    if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError(f"Pin mismatch for {path}")


def inputs(candidate, research):
    verify(candidate, J2)
    spec = json.loads(candidate.read_text())
    if (
        subprocess.check_output(["git", "-C", research, "rev-parse", "HEAD"], text=True).strip()
        != spec["head"]
    ):
        raise ValueError("Research HEAD mismatch")
    for name, digest in spec["source_sha256"].items():
        verify(research / name, digest)
    for name, digest in spec["frozen_sha256"].items():
        verify(ROOT / name, digest)
    files = {}
    for a in spec["signal"]["assets"]:
        files[a] = {}
        for key, name in [
            ("tape", f"PKG-R22-S2-H6-DEV-20261216/cache/{a}/tape-87457126b3072903.npz"),
            ("features", f"PKG-R22-S2-MECH-SCREENS-20261216/cache/features_{a}_4h.json.gz"),
        ]:
            path = candidate.parents[1] / name
            verify(path, spec["artifact_sha256"][name])
            files[a][key] = str(path)
    return spec, files


def extract(research, spec, files, windows):
    paths = os.pathsep.join(
        str(research / "packages" / p / "src")
        for p in ("quant_research", "quant_core", "quant_transport", "quant_runtime")
    )
    return json.loads(
        subprocess.check_output(
            [sys.executable, "-B", Path(__file__).with_name("reference.py")],
            env={**os.environ, "PYTHONPATH": paths, "TRADE_MODE": "DISABLED"},
            input=json.dumps({"spec": spec, "files": files, "windows": windows, "cases": CASES}),
            text=True,
        )
    )


WINDOWS = [
    (ms("2024-02-01"), ms("2024-03-06"), False),
    (ms("2025-05-01"), ms("2025-06-05"), False),
    (ms("2025-11-23"), ms("2026-03-28"), False),
    (ms("2025-05-01"), ms("2025-06-05"), True),
]


def validate_binding(spec):
    from quant_core.execution_kernel.filters import HISTORICAL_FILTER_SCHEDULES
    from quant_core.pilot1 import NATIVE_TICK, POST_DEV, thresholds_at

    for a, folds in spec["signal"]["q40"].items():
        assert [e.as_dict() for e in HISTORICAL_FILTER_SCHEDULES[a].entries] == spec["C1"][
            "filters"
        ][a]["entries"]
        assert NATIVE_TICK[a] == D(spec["C1"]["terms"][a]["tick"])
        for row in folds:
            assert thresholds_at(row["boundary_ms"])[1][a] == D(str(row["q60_threshold"]))
        assert thresholds_at(POST_DEV)[1][a] == D(str(folds[-1]["q60_threshold"]))
    for row in spec["secondary"]["alpha01"]["folds"].values():
        assert thresholds_at(row["fold_start_ms"])[1]["thr_any_hi_q89"] == D(
            str(row["thr_any_hi_q89"])
        )


def main():
    if not __debug__ or os.environ.get("TRADE_MODE", "DISABLED") != "DISABLED":
        raise RuntimeError("J3-A requires assertions and TRADE_MODE=DISABLED")
    candidate, research, output = map(Path, sys.argv[1:])
    spec, files = inputs(candidate, research)
    sys.path[:0] = [
        str(ROOT / "packages" / p / "src")
        for p in ("quant_core", "quant_transport", "quant_runtime")
    ]
    from runtime import replay

    from quant_core.pilot1 import PILOT_STRATEGIES, THRESHOLDS

    validate_binding(spec)
    assert all(
        spec["dev"]["first_ms"] <= start < end < spec["dev"]["dev_cutoff_ms"]
        for start, end, _ in WINDOWS
    )
    expected = extract(research, spec, files, WINDOWS)
    report = []
    restarts = {}
    for i, window in enumerate(WINDOWS):
        results = replay(files, window, CASES, restarts)
        for j, result in enumerate(results):
            row = compare(result, expected[i * len(CASES) + j], window, CASES[j])
            report.append(row)
            print({k: v for k, v in row.items() if k not in {"trace_sha256", "trace"}}, flush=True)
    assert set(restarts) == {"position", "defer"}
    assert report[2]["uplifts"] and report[3]["funding"] and report[3]["trails"]
    assert report[8]["uplifts"] and report[8]["confirmed"] and report[8]["expired"]
    assert report[9]["partials"]
    output.mkdir(parents=True, exist_ok=True)
    for name, body in [
        (
            "golden_parity_report",
            {
                "candidate_sha256": J2,
                "research": spec["head"],
                "diffs": 0,
                "artifact_sha256": THRESHOLDS.artifact_sha256,
                "specs": {k: v.digest for k, v in PILOT_STRATEGIES.items()},
                "windows": report,
                "worker_count": 1,
                "precision": 40,
                "tolerance": "0",
                "mode": "SIMULATION",
                "purge_ms": spec["dev"]["purge_ms"],
                "event_definition": "Each OPEN, EXIT, PROTECTIVE or FUNDING posting",
                "exit_categories": {
                    "PROTECTIVE": "STOP",
                    "X3_INVAL_*": "X3",
                    "X3P_*": "X3_PROT",
                    "TIME": "TIME_CAP",
                },
                "input_sha256": {
                    name: digest
                    for name, digest in spec["artifact_sha256"].items()
                    if "/cache/" in name
                },
                "frozen_sha256": spec["frozen_sha256"],
                "native_ticks": {a: c["tick"] for a, c in spec["C1"]["terms"].items()},
                "filter_schedules": spec["C1"]["filters"],
            },
        ),
        ("post_dev_threshold_artifact", THRESHOLDS.to_canonical_dict()),
        ("state_roundtrip_report", restarts),
    ]:
        (output / (name + ".json")).write_text(
            json.dumps(body, sort_keys=True, indent=2, default=str) + "\n"
        )


def compare(result, reference, window, case):
    actual = {
        "decisions": result.decisions,
        "postings": result.postings,
        "nav": result.engine.marked_nav(),
    }
    for key in ("decisions", "postings"):
        left, right = actual[key], reference[key]
        for idx, (a, b) in enumerate(zip(left, right, strict=True)):
            if a.keys() != b.keys():
                raise AssertionError((key, idx, a, b))
            for field, value in a.items():
                other = b[field]
                if value != (D(other) if isinstance(value, D) and other is not None else other):
                    raise AssertionError((window, case, key, idx, field, a, b))
    delta = actual["nav"] - D(reference["nav"])
    assert delta == 0 and not result.active and actual["nav"] == D(reference["nav"])
    assert result.engine.ledger.verify_event_ordering()["local_processing_monotonic"]
    assert not result.engine.has_uncovered_protection()
    assert not any(s.payload.get("pending_confirmation") for s in result.states.values())
    rows = actual["decisions"]
    events = actual["postings"]
    return {
        "start_ms": window[0],
        "end_exclusive_ms": window[1],
        "scenario": "BTCUSDT volume=1 at 1746100800000 for partial stress" if window[2] else "DEV",
        "lane": case[0],
        "cost": case[1],
        "signals": len(rows),
        "sync_signals": sum(r["batch_sync_count"] >= 2 for r in rows),
        "exit_counts": dict(Counter(r["exit_reason"] for r in rows if r["exit_reason"])),
        "entry_before_ms": window[1] - 267000000,
        "trace": actual,
        "trades": sum(bool(r["qty"]) for r in rows),
        "events": len(events),
        "funding": sum(p["phase"] == "FUNDING" for p in events),
        "partials": sum(p["phase"] == "OPEN" for p in events) - sum(bool(r["qty"]) for r in rows),
        "trails": sum("TRAIL" in str(r["exit_reason"]) for r in rows),
        "uplifts": sum(r["uplift"] for r in rows),
        "confirmed": sum(r["confirmation"] == "E_CONFIRMED_5M" for r in rows),
        "expired": sum("E_WAIT" in str(r["confirmation"]) for r in rows),
        "trace_sha256": hashlib.sha256(
            json.dumps(actual, default=str, sort_keys=True).encode()
        ).hexdigest(),
        "nav": str(actual["nav"]),
        "reference_nav": reference["nav"],
        "delta_nav": str(delta.normalize()),
        "diffs": 0,
    }


if __name__ == "__main__":
    main()
