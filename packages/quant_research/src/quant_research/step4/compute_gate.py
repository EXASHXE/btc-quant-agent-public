"""Unified RW-lock compute gate for Step 4 local parallel execution."""

from __future__ import annotations

import fcntl
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

DEFAULT_LOCK_DIR: Path = Path("/tmp")
GATE_LOCK_NAME: str = "quant_r5_heavy.lock"
LIGHT_SLOT_NAMES: tuple[str, ...] = (
    "quant_step4_light_slot_0.lock",
    "quant_step4_light_slot_1.lock",
)
THREAD_ENV_VARS: tuple[str, ...] = (
    "OPENBLAS_NUM_THREADS",
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "ARROW_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
)
TIER1_MIN_MEM_MIB: int = 2560
TIER1_MAX_WORKERS: int = 3
TIER2_RESERVE_MIB: int = 2048
TIER2_WORKER_BUDGET_MIB: int = 1024
TIER2_MAX_WORKERS_CAP: int = 8
MEMINFO_PATH: Path = Path("/proc/meminfo")


class ComputeDeferredError(RuntimeError):
    """Raised when available host memory is below the safe execution floor."""


class ComputeGateTimeoutError(TimeoutError):
    """Raised when a lock slot cannot be acquired before the timeout expires."""


@dataclass(frozen=True, slots=True)
class ComputeGrant:
    """Resource grant yielded by Tier 1 / Tier 2 compute gate context managers."""

    tier: str
    slot: int | None
    max_workers: int
    mem_available_mib: int
    reserve_mib: int
    worker_budget_mib: int | None
    pinned_threads: int = 1


def read_mem_available_mib(meminfo_path: Path = MEMINFO_PATH) -> int:
    """Read MemAvailable in MiB from /proc/meminfo."""
    text = meminfo_path.read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1]) // 1024
    raise RuntimeError(f"MemAvailable not found in {meminfo_path}")


def compute_tier2_max_workers(
    mem_available_mib: int,
    *,
    reserve_mib: int = TIER2_RESERVE_MIB,
    worker_budget_mib: int = TIER2_WORKER_BUDGET_MIB,
    cap: int = TIER2_MAX_WORKERS_CAP,
) -> int:
    """Compute safe Tier 2 worker count; raise ComputeDeferredError if < 1."""
    if worker_budget_mib <= 0:
        raise ValueError("worker_budget_mib must be positive")
    max_workers = min(cap, (mem_available_mib - reserve_mib) // worker_budget_mib)
    if max_workers < 1:
        raise ComputeDeferredError(
            f"Tier 2 deferred: MemAvailable={mem_available_mib} MiB < "
            f"reserve({reserve_mib}) + worker_budget({worker_budget_mib}) MiB"
        )
    return int(max_workers)


def build_pinned_env(threads: int = 1) -> dict[str, str]:
    """Return a copy of os.environ with BLAS/OMP/Arrow thread counts pinned pre-spawn."""
    value = str(threads)
    env = os.environ.copy()
    for key in THREAD_ENV_VARS:
        env[key] = value
    return env


@contextmanager
def pinned_thread_env(threads: int = 1) -> Iterator[dict[str, str]]:
    """Pin BLAS/OMP/Arrow thread env vars and restore prior values on exit."""
    value = str(threads)
    previous = {key: os.environ.get(key) for key in THREAD_ENV_VARS}
    pinned = {key: value for key in THREAD_ENV_VARS}
    os.environ.update(pinned)
    try:
        yield pinned
    finally:
        for key, old in previous.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


def _open_lock_file(path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    return os.open(path, os.O_CREAT | os.O_RDWR, 0o600)


def _acquire_flock(
    fd: int,
    mode: int,
    *,
    timeout_s: float | None,
    poll_interval_s: float,
    label: str,
) -> None:
    if timeout_s is None:
        fcntl.flock(fd, mode)
        return
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return
        except BlockingIOError as exc:
            if time.monotonic() >= deadline:
                raise ComputeGateTimeoutError(f"Timed out acquiring {label}") from exc
            time.sleep(poll_interval_s)


def _acquire_light_slot(
    slot_paths: tuple[Path, ...],
    *,
    timeout_s: float | None,
    poll_interval_s: float,
) -> tuple[int, int]:
    deadline = None if timeout_s is None else time.monotonic() + max(0.0, timeout_s)
    fds = [_open_lock_file(p) for p in slot_paths]
    try:
        while True:
            for idx, fd in enumerate(fds):
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    for other_idx, other_fd in enumerate(fds):
                        if other_idx != idx:
                            os.close(other_fd)
                    return idx, fd
                except BlockingIOError:
                    continue
            if deadline is not None and time.monotonic() >= deadline:
                raise ComputeGateTimeoutError(
                    f"Timed out acquiring Tier 1 light slot ({len(slot_paths)} busy)"
                )
            time.sleep(poll_interval_s)
    except BaseException:
        for fd in fds:
            try:
                os.close(fd)
            except OSError:
                pass
        raise


def _release_fd(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def tier1_light_slot(
    *,
    lock_dir: Path | str = DEFAULT_LOCK_DIR,
    requested_workers: int = 1,
    timeout_s: float | None = 30.0,
    poll_interval_s: float = 0.02,
    min_mem_mib: int = TIER1_MIN_MEM_MIB,
    mem_available_mib: int | None = None,
    meminfo_path: Path = MEMINFO_PATH,
) -> Iterator[ComputeGrant]:
    """Acquire 1 of 2 light slots FIRST, then shared global gate (intra-task workers <= 3)."""
    base = Path(lock_dir)
    gate_path = base / GATE_LOCK_NAME
    slot_paths = tuple(base / name for name in LIGHT_SLOT_NAMES)
    start = time.monotonic()

    slot_idx, slot_fd = _acquire_light_slot(
        slot_paths,
        timeout_s=timeout_s,
        poll_interval_s=poll_interval_s,
    )
    gate_fd: int | None = None
    try:
        remaining = None if timeout_s is None else max(0.0, timeout_s - (time.monotonic() - start))
        gate_fd = _open_lock_file(gate_path)
        _acquire_flock(
            gate_fd,
            fcntl.LOCK_SH,
            timeout_s=remaining,
            poll_interval_s=poll_interval_s,
            label=f"Tier 1 global LOCK_SH ({gate_path})",
        )
        mem_mib = (
            int(mem_available_mib)
            if mem_available_mib is not None
            else read_mem_available_mib(meminfo_path)
        )
        if mem_mib < min_mem_mib:
            raise ComputeDeferredError(
                f"Tier 1 deferred: MemAvailable={mem_mib} MiB < min_mem_mib={min_mem_mib} MiB"
            )
        workers = min(max(1, int(requested_workers)), TIER1_MAX_WORKERS)
        grant = ComputeGrant(
            tier="TIER1_LIGHT",
            slot=slot_idx,
            max_workers=workers,
            mem_available_mib=mem_mib,
            reserve_mib=min_mem_mib,
            worker_budget_mib=None,
            pinned_threads=1,
        )
        with pinned_thread_env(1):
            yield grant
    finally:
        if gate_fd is not None:
            _release_fd(gate_fd)
        _release_fd(slot_fd)


@contextmanager
def tier2_heavy_exclusive(
    *,
    lock_dir: Path | str = DEFAULT_LOCK_DIR,
    requested_workers: int | None = None,
    timeout_s: float | None = 60.0,
    poll_interval_s: float = 0.02,
    reserve_mib: int = TIER2_RESERVE_MIB,
    worker_budget_mib: int = TIER2_WORKER_BUDGET_MIB,
    max_workers_cap: int = TIER2_MAX_WORKERS_CAP,
    mem_available_mib: int | None = None,
    meminfo_path: Path = MEMINFO_PATH,
) -> Iterator[ComputeGrant]:
    """Acquire exclusive global gate (drains Tier 1, blocks new Tier 1 entries)."""
    gate_path = Path(lock_dir) / GATE_LOCK_NAME
    gate_fd = _open_lock_file(gate_path)
    try:
        _acquire_flock(
            gate_fd,
            fcntl.LOCK_EX,
            timeout_s=timeout_s,
            poll_interval_s=poll_interval_s,
            label=f"Tier 2 global LOCK_EX ({gate_path})",
        )
        mem_mib = (
            int(mem_available_mib)
            if mem_available_mib is not None
            else read_mem_available_mib(meminfo_path)
        )
        max_workers = compute_tier2_max_workers(
            mem_mib,
            reserve_mib=reserve_mib,
            worker_budget_mib=worker_budget_mib,
            cap=max_workers_cap,
        )
        if requested_workers is not None:
            max_workers = min(max(1, int(requested_workers)), max_workers)
        grant = ComputeGrant(
            tier="TIER2_HEAVY",
            slot=None,
            max_workers=max_workers,
            mem_available_mib=mem_mib,
            reserve_mib=reserve_mib,
            worker_budget_mib=worker_budget_mib,
            pinned_threads=1,
        )
        with pinned_thread_env(1):
            yield grant
    finally:
        _release_fd(gate_fd)
