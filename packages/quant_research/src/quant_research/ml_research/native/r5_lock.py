"""Strict R5 exclusive heavy-workload lock and resource admission guard for ML-03B.

Enforces QUANT MODEL_AND_RESOURCE_ROUTING.md §5-§7:
- Exclusive flock on /tmp/quant-wave-d-heavy.lock
- Strict identity verification: root-owned (uid==0), regular file, mode 0600, nlink==1,
  and open-fd fstat matching live path lstat on (st_dev, st_ino).
- Never recreates, replaces, deletes, chmods broadly, or bypasses the lock.
- Bounded non-busy wait/recheck <= 180s; raises R5LockHoldError (HOLD) on timeout.
- R5 Ordinary admission after lock and before each batch: MemAvailable >= 640 MiB; if
  < 1200 MiB require SwapFree >= 512 MiB and no sustained severe PSI pressure.
- Samples process-group RSS (1400 MiB advisory), PSI, SwapFree, and kernel OOM kills.
"""

from __future__ import annotations

import fcntl
import os
import re
import resource
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...ml_data.feature_store.runtime import (
    R5ResourcePolicy,
    ResourceAdmissionError,
    ResourceSnapshot,
    evaluate_r5_resource_admission,
    sample_resource_snapshot,
)

DEFAULT_HEAVY_LOCK_PATH = Path("/tmp/quant-wave-d-heavy.lock")
ADVISORY_GROUP_RSS_MIB = 1400.0
DEFAULT_LOCK_WAIT_MAX_SECONDS = 180.0
_VMSTAT_OOM_RE = re.compile(r"^oom_kill\s+(\d+)$", re.MULTILINE)


class R5LockHoldError(RuntimeError):
    """Raised when R5 heavy lock cannot be verified or acquired within budget (HOLD)."""

    disposition: str = "HOLD"


@dataclass(frozen=True, slots=True)
class VerifiedHeavyLockReceipt:
    """Verified inode/path identity and resource admission telemetry for an R5 lock hold."""

    lock_path: str
    device: int
    inode: int
    uid: int
    mode_octal: str
    nlink: int
    wait_seconds: float
    path_fd_identity_verified: bool
    oom_kill_count_start: int | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "lock_path": self.lock_path,
            "device": self.device,
            "inode": self.inode,
            "uid": self.uid,
            "mode_octal": self.mode_octal,
            "nlink": self.nlink,
            "wait_seconds": round(self.wait_seconds, 3),
            "path_fd_identity_verified": self.path_fd_identity_verified,
            "oom_kill_count_start": self.oom_kill_count_start,
        }


def read_kernel_oom_kill_count(proc_vmstat: Path = Path("/proc/vmstat")) -> int | None:
    """Read cumulative kernel oom_kill counter from /proc/vmstat if readable."""
    if not proc_vmstat.is_file():
        return None
    text = proc_vmstat.read_text(encoding="utf-8")
    m = _VMSTAT_OOM_RE.search(text)
    return int(m.group(1)) if m else None


def read_process_group_rss_mib(pgrp: int | None = None) -> float:
    """Sum VmRSS across processes in the current process group (falls back to self RSS)."""
    target_pgrp = os.getpgrp() if pgrp is None else pgrp
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0)
    total_kib = 0
    found_any = False
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            if os.getpgid(pid) != target_pgrp:
                continue
            status_text = (entry / "status").read_text(encoding="utf-8")
        except OSError:
            continue
        for line in status_text.splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    total_kib += int(parts[1])
                    found_any = True
                break
    if not found_any:
        return sample_resource_snapshot().process_rss_mib
    return float(total_kib / 1024.0)


def apply_thread_caps(max_threads: int = 1) -> dict[str, str]:
    """Cap BLAS/OMP/numexpr threads for bounded CPU/memory footprint."""
    val = str(max(1, int(max_threads)))
    applied: dict[str, str] = {}
    for var in (
        "OMP_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS",
    ):
        os.environ[var] = val
        applied[var] = val
    return applied


def _verify_lock_stat(
    st_fd: os.stat_result,
    st_path: os.stat_result,
    *,
    lock_path: Path,
    require_root_owner: bool = True,
) -> None:
    if not stat.S_ISREG(st_fd.st_mode) or not stat.S_ISREG(st_path.st_mode):
        raise R5LockHoldError(f"R5 lock path is not a regular file: {lock_path}")
    if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
        raise R5LockHoldError(
            f"R5 lock open-fd/path inode mismatch for {lock_path}: "
            f"fd=({st_fd.st_dev},{st_fd.st_ino}) != path=({st_path.st_dev},{st_path.st_ino})"
        )
    if require_root_owner and st_fd.st_uid != 0:
        raise R5LockHoldError(
            f"R5 lock must be root-owned (uid=0), got uid={st_fd.st_uid}: {lock_path}"
        )
    mode = stat.S_IMODE(st_fd.st_mode)
    if mode != 0o600:
        raise R5LockHoldError(
            f"R5 lock mode must be 0600, got {oct(mode)}: {lock_path}"
        )
    if st_fd.st_nlink != 1:
        raise R5LockHoldError(
            f"R5 lock must have nlink==1, got nlink={st_fd.st_nlink}: {lock_path}"
        )


def sample_r5_telemetry(
    *,
    policy: R5ResourcePolicy | None = None,
    enforce_admission: bool = True,
) -> dict[str, Any]:
    """Capture R5 snapshot (MemAvailable, SwapFree, PSI, group RSS, OOM kills) and check gates."""
    snap: ResourceSnapshot = sample_resource_snapshot()
    if enforce_admission:
        evaluate_r5_resource_admission(snap, policy=policy or R5ResourcePolicy())
    group_rss_mib = read_process_group_rss_mib()
    oom_kills = read_kernel_oom_kill_count()
    return {
        **snap.as_dict(),
        "process_group_rss_mib": round(group_rss_mib, 2),
        "advisory_group_rss_mib": ADVISORY_GROUP_RSS_MIB,
        "group_rss_exceeds_advisory": group_rss_mib > ADVISORY_GROUP_RSS_MIB,
        "kernel_oom_kill_count": oom_kills,
    }


@contextmanager
def acquire_verified_r5_heavy_lock(
    lock_path: Path | str = DEFAULT_HEAVY_LOCK_PATH,
    *,
    max_wait_seconds: float = DEFAULT_LOCK_WAIT_MAX_SECONDS,
    poll_interval_seconds: float = 1.0,
    require_root_owner: bool = True,
    policy: R5ResourcePolicy | None = None,
) -> Iterator[tuple[VerifiedHeavyLockReceipt, dict[str, Any]]]:
    """Acquire /tmp/quant-wave-d-heavy.lock with strict inode/mode/owner verification.

    Never deletes, replaces, or chmods the lock file. If the lock file does not exist,
    creates it cleanly with O_CREAT|O_NOFOLLOW and mode 0600 (respecting umask check).
    """
    target = Path(lock_path)
    if max_wait_seconds > DEFAULT_LOCK_WAIT_MAX_SECONDS:
        raise R5LockHoldError(
            f"R5 wait budget cannot exceed {DEFAULT_LOCK_WAIT_MAX_SECONDS}s, got {max_wait_seconds}"
        )

    open_flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(target), open_flags, 0o600)
    except OSError as exc:
        raise R5LockHoldError(f"Unable to open R5 lock {target}: {exc}") from exc

    locked = False
    t0 = time.monotonic()
    try:
        st_fd_pre = os.fstat(fd)
        st_path_pre = os.lstat(str(target))
        _verify_lock_stat(
            st_fd_pre,
            st_path_pre,
            lock_path=target,
            require_root_owner=require_root_owner,
        )

        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                elapsed = time.monotonic() - t0
                if elapsed >= max_wait_seconds:
                    raise R5LockHoldError(
                        f"HOLD: R5 heavy lock {target} held by another workload for "
                        f">= {max_wait_seconds:.1f}s; refusing to bypass"
                    ) from None
                time.sleep(min(poll_interval_seconds, max(0.05, max_wait_seconds - elapsed)))

        # Re-verify open-fd vs path inode identity AFTER acquiring flock
        st_fd_post = os.fstat(fd)
        st_path_post = os.lstat(str(target))
        _verify_lock_stat(
            st_fd_post,
            st_path_post,
            lock_path=target,
            require_root_owner=require_root_owner,
        )

        wait_s = time.monotonic() - t0
        oom_start = read_kernel_oom_kill_count()
        try:
            admission = sample_r5_telemetry(policy=policy, enforce_admission=True)
        except ResourceAdmissionError as exc:
            raise R5LockHoldError(f"HOLD: R5 resource admission failed after lock: {exc}") from exc

        receipt = VerifiedHeavyLockReceipt(
            lock_path=str(target),
            device=int(st_fd_post.st_dev),
            inode=int(st_fd_post.st_ino),
            uid=int(st_fd_post.st_uid),
            mode_octal=oct(stat.S_IMODE(st_fd_post.st_mode)),
            nlink=int(st_fd_post.st_nlink),
            wait_seconds=wait_s,
            path_fd_identity_verified=True,
            oom_kill_count_start=oom_start,
        )
        yield receipt, admission
    finally:
        if locked:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
