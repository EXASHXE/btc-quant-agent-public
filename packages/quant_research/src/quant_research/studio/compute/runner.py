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


def _strategy_key(spec):
    params = spec.get("params") or {}
    strat = spec.get("strategy", "template")
    preset = params.get("strategy_id") or params.get("preset_id") or params.get("profile_id")
    if isinstance(preset, str):
        return (strat, preset)
    units = params.get("units")
    arch = params.get("architecture")
    if units is not None or arch is not None:
        return (
            strat,
            arch,
            tuple(units) if isinstance(units, (list, tuple)) else units,
            params.get("base_architecture"),
            params.get("gross_scale"),
            params.get("derisk_scale"),
            params.get("derisk_vol_ratio"),
        )
    return (strat,)


def _pick_initial_indices(strat_keys, n_workers):
    """Interleave initial assignments across strategy buckets to maximize cache locality."""
    buckets = defaultdict(list)
    for i, sk in enumerate(strat_keys):
        buckets[sk].append(i)
    ordered = []
    keys = list(buckets)
    pos = {k: 0 for k in keys}
    while len(ordered) < n_workers:
        progressed = False
        for k in keys:
            idx = pos[k]
            if idx < len(buckets[k]):
                ordered.append(buckets[k][idx])
                pos[k] = idx + 1
                progressed = True
                if len(ordered) == n_workers:
                    break
        if not progressed:
            break
    return ordered


def _dynamic_worker(
    root,
    pending,
    strat_keys,
    initial_idx,
    claimed,
    lock,
    done_count,
    cache,
    reference_root,
):
    # No pandas objects, closures or Arrow thread pools cross the process boundary.
    pa.set_cpu_count(1)
    pa.set_io_thread_count(1)
    shared = market(pending[initial_idx][0], cache, reference_root)
    idx = initial_idx
    total = len(pending)
    while True:
        if (root / "cancel").exists():
            return
        spec, ids = pending[idx]
        _worker(root, spec, ids, shared)
        with lock:
            done_count.value += 1
            preferred = strat_keys[idx]
            next_idx = -1
            fallback = -1
            for j in range(total):
                if claimed[j] == 0:
                    if strat_keys[j] == preferred:
                        next_idx = j
                        break
                    if fallback == -1:
                        fallback = j
            if next_idx == -1:
                next_idx = fallback
            if next_idx == -1:
                return
            claimed[next_idx] = 1
            idx = next_idx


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
            ctx = multiprocessing.get_context("spawn")
            pending_groups = []
            launch_queue = []
            group_done_counters = []
            base_completed = status["completed"]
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
                if not pending:
                    continue
                strat_keys = [_strategy_key(spec) for spec, _ in pending]
                budget = max(worker_budget(spec) for spec, _ in pending)
                if limit == 1:
                    pending_groups.append((pending, budget))
                else:
                    n_workers = min(limit, len(pending))
                    initial_indices = _pick_initial_indices(strat_keys, n_workers)
                    claimed = ctx.Array("i", len(pending))
                    for init_i in initial_indices:
                        claimed[init_i] = 1
                    lock = ctx.Lock()
                    done_count = ctx.Value("i", 0)
                    group_done_counters.append(done_count)
                    for init_i in initial_indices:
                        launch_queue.append(
                            (pending, strat_keys, init_i, claimed, lock, done_count, budget)
                        )

            for pending, budget in pending_groups:
                if (root / "cancel").exists():
                    raise InterruptedError()
                if not admit_job(*memory(), budget, ()):
                    raise ComputeDeferredError("insufficient memory before launch")
                shared = market(pending[0][0], plan["cache"], plan["reference_root"])
                for spec, ids in pending:
                    if (root / "cancel").exists():
                        raise InterruptedError()
                    _worker(root, spec, ids, shared)
                    base_completed += 1
                    status["completed"] = base_completed
                    status["peak_workers"] = 1
                    update("running")
                del shared

            while launch_queue or live:
                if (root / "cancel").exists():
                    raise InterruptedError()
                for proc in list(live):
                    if proc.exitcode is not None:
                        proc.join()
                        live.pop(proc)
                        if proc.exitcode:
                            status["sigkill"] += int(proc.exitcode == -signal.SIGKILL)
                            raise RuntimeError(f"worker exit {proc.exitcode}")
                done_now = base_completed + sum(c.value for c in group_done_counters)
                if done_now != status["completed"]:
                    status["completed"] = done_now
                    update("running")
                if launch_queue and len(live) < limit:
                    item = launch_queue[0]
                    budget = item[6]
                    active = list(live.values())
                    if admit_job(*memory(), budget, active):
                        launch_queue.pop(0)
                        pending, strat_keys, init_i, claimed, lock, done_count, budget = item
                        proc = ctx.Process(
                            target=_dynamic_worker,
                            args=(
                                root,
                                pending,
                                strat_keys,
                                init_i,
                                claimed,
                                lock,
                                done_count,
                                plan["cache"],
                                plan["reference_root"],
                            ),
                        )
                        proc.start()
                        live[proc] = budget
                        status["peak_workers"] = max(status["peak_workers"], len(live))
                        continue
                    if not live:
                        raise ComputeDeferredError("insufficient memory before launch")
                if live:
                    time.sleep(0.025)
            status["completed"] = base_completed + sum(c.value for c in group_done_counters)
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
