"""One outer R5 gate. Spawned workers reopen immutable Feather and NumPy mappings."""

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


def _peak_mib():
    # Linux ru_maxrss can include the parent footprint before spawn's exec.
    # VmHWM belongs to this interpreter's address space.
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            return int(line.split()[1]) / 1024
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def worker_budget(spec):
    # Empirical L3 high-water marks: 762 MiB (majors), 1264 MiB (wide).
    count = len(spec.get("symbols", ()))
    bucket = 0 if count <= 4 else 1 if count <= 10 else 2
    budgets = (896, 1152, 1536) if spec["stage"].startswith("L3") else (512, 768, 1024)
    return max(budgets[bucket], int(spec.get("rss_mib", 0)))


def admit_job(available, swap, predicted, active=()):
    return (
        predicted > 0
        and available >= 1536 + sum(active) + predicted
        and (available >= 1200 or swap >= 512)
        and len(active) < 6
    )


def oom():
    for p in (Path("/sys/fs/cgroup/memory.events"), Path("/proc/vmstat")):
        if p.is_file():
            for line in p.read_text().splitlines():
                if line.startswith("oom_kill "):
                    return int(line.split()[1])
    return None


def _worker(root, spec, ids, shared):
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
                "pid": os.getpid(),
                "peak_mib": _peak_mib(),
            },
        )
        path.rename(root / key)


def _shard(root, jobs, cache, reference_root):
    # No pandas objects, closures or Arrow thread pools cross the process boundary.
    pa.set_cpu_count(1)
    pa.set_io_thread_count(1)
    shared = market(jobs[0][0], cache, reference_root)
    for spec, ids in jobs:
        _worker(root, spec, ids, shared)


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
                    timeout_s=180,
                    reserve_mib=1536,
                    worker_budget_mib=min(map(worker_budget, plan["specs"])),
                    max_workers_cap=6,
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
            shards = []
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
                # Amortize spawn and preparation across variants of the same market.
                for i in range(min(limit, len(pending))):
                    jobs = pending[i::limit]
                    shards.append((jobs, max(worker_budget(spec) for spec, _ in jobs)))

            ctx = multiprocessing.get_context("spawn")
            while shards or live:
                if (root / "cancel").exists():
                    raise InterruptedError()
                for proc in list(live):
                    if proc.exitcode is not None:
                        proc.join()
                        _, count = live.pop(proc)
                        if proc.exitcode:
                            status["sigkill"] += int(proc.exitcode == -signal.SIGKILL)
                            raise RuntimeError(f"worker exit {proc.exitcode}")
                        status["completed"] += count
                        update("running")
                if shards and len(live) < limit:
                    jobs, budget = shards[0]
                    active = [mib for mib, _ in live.values()]
                    if admit_job(*memory(), budget, active):
                        shards.pop(0)
                        if limit == 1:
                            shared = market(jobs[0][0], plan["cache"], plan["reference_root"])
                            for spec, ids in jobs:
                                if (root / "cancel").exists():
                                    raise InterruptedError()
                                _worker(root, spec, ids, shared)
                                status["completed"] += 1
                                status["peak_workers"] = 1
                                update("running")
                            del shared
                        else:
                            proc = ctx.Process(
                                target=_shard,
                                args=(root, jobs, plan["cache"], plan["reference_root"]),
                            )
                            proc.start()
                            live[proc] = budget, len(jobs)
                            status["peak_workers"] = max(status["peak_workers"], len(live))
                        continue
                    if not live:
                        raise ComputeDeferredError("insufficient memory before launch")
                if live:
                    time.sleep(0.025)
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
                p.join(timeout=5)
                if p.is_alive():
                    p.kill()
                    p.join()
                    status["sigkill"] += 1
            after = oom()
            status["host_oom_delta"] = None if before is None or after is None else after - before
            update(state)
    return status
