"""One outer R5 gate. Shared read-only inputs are inherited via Linux fork."""

import contextlib
import multiprocessing
import os
import resource
import shutil
import signal
import tempfile
import time
from collections import defaultdict
from pathlib import Path

import pyarrow as pa

from ...step4.compute_gate import ComputeDeferredError, tier2_heavy_exclusive
from ...step4.workbench.hygiene import append_registry
from ..engine.evaluate import evaluate, market, market_key
from .store import atomic, identity, provenance, read, seal, verify


def memory():
    values = {
        line.split(":")[0]: int(line.split()[1]) // 1024
        for line in Path("/proc/meminfo").read_text().splitlines()
        if line.startswith(("MemAvailable:", "SwapFree:"))
    }
    return values["MemAvailable"], values["SwapFree"]


def admit_job(available, swap, predicted, active=()):
    return (
        predicted > 0
        and available >= 1536 + sum(active) + predicted
        and (available >= 1200 or swap >= 512)
        and len(active) < min(6, max(1, (available - 1536) // 700))
    )


def oom():
    for p in (Path("/sys/fs/cgroup/memory.events"), Path("/proc/vmstat")):
        if p.is_file():
            for line in p.read_text().splitlines():
                if line.startswith("oom_kill "):
                    return int(line.split()[1])
    return None


def _worker(root, spec, ids, shared):
    if multiprocessing.parent_process() is not None:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
    start = time.monotonic()
    key = ids["execution_id"]
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        path = Path(tmp)
        result = evaluate(spec, shared, path)
        seal(path, spec, ids, result)
        atomic(
            path / "metrics.json",
            {
                "seconds": time.monotonic() - start,
                "peak_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
            },
        )
        path.rename(root / key)


def run(root):
    plan = read(root / "plan.json")
    status = read(root / "status.json")
    before = oom()
    live = {}

    def update(state):
        status.update(state=state, pid=os.getpid())
        atomic(root / "status.json", status)

    def stop(*_):
        raise InterruptedError()

    with contextlib.ExitStack() as stack:
        for sig in (signal.SIGINT, signal.SIGTERM):
            stack.callback(signal.signal, sig, signal.signal(sig, stop))
        try:
            update("waiting")
            gate = stack.enter_context(
                tier2_heavy_exclusive(
                    timeout_s=180, reserve_mib=1536, worker_budget_mib=700, max_workers_cap=6
                )
            )
            pa.set_cpu_count(1)
            pa.set_io_thread_count(1)
            if provenance() != plan["provenance"]:
                raise ValueError("execution provenance changed")
            update("running")
            groups = defaultdict(list)
            seen = set()
            for spec in plan["specs"]:
                ids = identity(spec, plan["provenance"])
                key = ids["execution_id"]
                if key not in seen:
                    groups[market_key(spec)].append((spec, ids))
                    seen.add(key)
            limit = min(gate.max_workers, plan["workers"])
            for group in groups.values():
                pending = []
                for spec, ids in group:
                    path = root / ids["execution_id"]
                    if "parent" in plan and not path.exists():
                        old = Path(plan["parent"]) / path.name
                        if old.exists():
                            verify(old, spec, ids)
                            if any(f.is_symlink() for f in old.iterdir()):
                                raise ValueError("linked parent evidence")
                            shutil.copytree(old, path)
                    if path.exists():
                        verify(path, spec, ids)
                        status["reused"] += 1
                    else:
                        pending.append((spec, ids))
                shared = None
                while pending or live:
                    if (root / "cancel").exists():
                        raise InterruptedError()
                    for proc in list(live):
                        if proc.exitcode is not None:
                            proc.join()
                            del live[proc]
                            if proc.exitcode:
                                status["sigkill"] += int(proc.exitcode == -signal.SIGKILL)
                                raise RuntimeError(f"worker exit {proc.exitcode}")
                            status["completed"] += 1
                            update("running")
                    if pending and len(live) < limit:
                        spec, ids = pending[0]
                        budget = max(
                            700,
                            int(
                                spec.get("rss_mib", 1000 if spec["stage"].startswith("L3") else 700)
                            ),
                        )
                        if admit_job(*memory(), budget, live.values()):
                            if shared is None:
                                shared = market(spec, plan["cache"], plan["reference_root"])
                                continue
                            if limit == 1:
                                _worker(root, spec, ids, shared)
                                status["completed"] += 1
                                status["peak_workers"] = 1
                                pending.pop(0)
                                update("running")
                                continue
                            proc = multiprocessing.get_context("fork").Process(
                                target=_worker, args=(root, spec, ids, shared)
                            )
                            proc.start()
                            live[proc] = budget
                            pending.pop(0)
                            status["peak_workers"] = max(status["peak_workers"], len(live))
                            continue
                        if not live:
                            raise ComputeDeferredError("insufficient memory before launch")
                    if live:
                        time.sleep(0.025)
                del shared
            rows = []
            for spec in plan["specs"]:
                ids = identity(spec, plan["provenance"])
                doc = verify(root / ids["execution_id"], spec, ids)
                ok = doc["result"].get("valid", True) and all(
                    a["valid"] for a in doc["result"].get("accounts", {}).values()
                )
                rows.append(
                    {
                        "id": ids["execution_id"],
                        "family_and_mechanism": spec.get("strategy", "template"),
                        "variant_and_components": spec.get("params", {}),
                        "status": "INCONCLUSIVE" if ok else "INVALID",
                        "failure_class": "none" if ok else "engineering_invalid",
                        "evidence_summary": f"{ids['execution_id']}/result.json",
                        "provenance": dict(plan["provenance"], **ids),
                        "revival_or_lineage": "offline engineering only",
                    }
                )
            for row in {r["id"]: r for r in rows}.values():
                append_registry(root / "registry.tmp", row)
            os.replace(root / "registry.tmp", root / "registry.jsonl")
            state = "completed"
        except InterruptedError:
            state = "cancelled"
        except ComputeDeferredError as exc:
            status["error"] = str(exc)
            state = "deferred"
        except Exception as exc:  # noqa: BLE001 - controller must record terminal failures
            status["error"] = str(exc)
            status["failures"] += 1
            state = "failed"
        finally:
            for p in live:
                if p.is_alive():
                    p.terminate()
                p.join()
            after = oom()
            status["host_oom_delta"] = None if before is None or after is None else after - before
            update(state)
    return status
