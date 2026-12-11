"""Runtime controls for DATA04 R2: streaming source checksums, R5 lock, and memory admission."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import resource
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..._common import ResearchError, local_path
from ..readers import _parse_hive_segments, _period_exceeds_holdout

_PSI_METRIC_RE = re.compile(r"(\w+)=([0-9]+(?:\.[0-9]+)?)")


class ResourceAdmissionError(ResearchError):
    """Raised when live host memory/swap/pressure fails R5 Ordinary admission gates."""


@dataclass(frozen=True, slots=True)
class SourceManifestVerification:
    """Receipt from streaming verification of source manifest(s) and locator SHA-256 checksums."""

    manifest_path: str
    manifest_sha256: str
    sealed_manifest_path: str | None
    sealed_manifest_sha256: str | None
    expected_manifest_sha256: str | None
    entries_checked: int
    verified_file_count: int
    verified_bytes: int
    locator_checksums_verified: bool
    boundary_violations: int = 0
    checksum_mismatches: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "manifest_path": self.manifest_path,
            "manifest_sha256": self.manifest_sha256,
            "sealed_manifest_path": self.sealed_manifest_path,
            "sealed_manifest_sha256": self.sealed_manifest_sha256,
            "expected_manifest_sha256": self.expected_manifest_sha256,
            "entries_checked": self.entries_checked,
            "verified_file_count": self.verified_file_count,
            "verified_bytes": self.verified_bytes,
            "locator_checksums_verified": self.locator_checksums_verified,
            "boundary_violations": self.boundary_violations,
            "checksum_mismatches": self.checksum_mismatches,
        }


def stream_file_sha256(path: Path | str, *, chunk_bytes: int = 1 << 20) -> tuple[str, int]:
    """Compute SHA-256 hex digest and byte size using bounded streaming reads."""
    target = local_path(path)
    if not target.is_file():
        raise ResearchError(f"File not found for SHA-256 verification: {target}")
    digest = hashlib.sha256()
    total_bytes = 0
    with target.open("rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_bytes), b""):
            digest.update(chunk)
            total_bytes += len(chunk)
    return digest.hexdigest(), total_bytes


def _check_locator_boundary(loc_path: Path) -> None:
    parts_lower = [p.casefold() for p in loc_path.parts]
    if any("holdout" in p for p in parts_lower):
        raise ResearchError(f"Source manifest locator references holdout path: {loc_path}")
    if "raw" in parts_lower:
        raise ResearchError(f"Source manifest locator references raw staging path: {loc_path}")
    period = _parse_hive_segments(loc_path).get("period")
    if period and _period_exceeds_holdout(period):
        raise ResearchError(
            f"Source manifest locator period {period!r} overlaps sealed holdout: {loc_path}"
        )


def verify_source_manifest_integrity(
    manifest_path: Path | str,
    *,
    expected_manifest_sha256: str | None = None,
    sealed_manifest_path: Path | str | None = None,
    verify_locator_checksums: bool = True,
    enforce_research_boundary: bool = True,
    chunk_bytes: int = 1 << 20,
) -> SourceManifestVerification:
    """Verify active/sealed source manifests and stream-check every locator SHA-256."""
    active = local_path(manifest_path)
    active_sha, _ = stream_file_sha256(active, chunk_bytes=chunk_bytes)
    norm_expected = expected_manifest_sha256.strip().lower() if expected_manifest_sha256 else None
    if norm_expected is not None and active_sha != norm_expected:
        raise ResearchError(
            f"Source manifest SHA-256 mismatch for {active}: "
            f"got {active_sha}, expected {norm_expected}"
        )

    sealed_str: str | None = None
    sealed_sha: str | None = None
    if sealed_manifest_path is not None:
        sealed = local_path(sealed_manifest_path)
        sealed_sha, _ = stream_file_sha256(sealed, chunk_bytes=chunk_bytes)
        sealed_str = str(sealed)
        if sealed_sha != active_sha:
            raise ResearchError(
                f"Active and sealed source manifests diverge: active={active_sha}, sealed={sealed_sha}"
            )
        if norm_expected is not None and sealed_sha != norm_expected:
            raise ResearchError(
                f"Sealed manifest SHA-256 mismatch for {sealed}: "
                f"got {sealed_sha}, expected {norm_expected}"
            )

    payload = json.loads(active.read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise ResearchError(f"Source manifest must be a JSON object: {active}")

    entries = payload.get("entries")
    if entries is None:
        return SourceManifestVerification(
            manifest_path=str(active),
            manifest_sha256=active_sha,
            sealed_manifest_path=sealed_str,
            sealed_manifest_sha256=sealed_sha,
            expected_manifest_sha256=norm_expected,
            entries_checked=0,
            verified_file_count=0,
            verified_bytes=0,
            locator_checksums_verified=False,
        )

    if not isinstance(entries, list):
        raise ResearchError("Source manifest 'entries' must be a list")

    verified_files = 0
    verified_bytes = 0
    seen_files: dict[str, str] = {}

    for idx, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            raise ResearchError(f"Source manifest entries[{idx}] must be a JSON object")
        raw_loc = entry.get("locator")
        locs = list(raw_loc) if isinstance(raw_loc, list) else [raw_loc]
        meta = entry.get("metadata") if isinstance(entry.get("metadata"), Mapping) else {}
        raw_shas = entry.get("locator_sha256s") or meta.get("locator_sha256s")
        sha_map: Mapping[str, Any] = raw_shas if isinstance(raw_shas, Mapping) else {}

        for loc in locs:
            loc_str = str(loc)
            loc_path = local_path(loc_str)
            if enforce_research_boundary:
                _check_locator_boundary(loc_path)
            if not verify_locator_checksums:
                continue
            expected_file_sha = sha_map.get(loc_str) or sha_map.get(str(loc_path))
            if not expected_file_sha or not isinstance(expected_file_sha, str):
                raise ResearchError(
                    f"Missing locator_sha256s checksum for entry[{idx}] locator: {loc_str}"
                )
            exp_hex = expected_file_sha.strip().lower()
            cached = seen_files.get(str(loc_path))
            if cached is not None:
                if cached != exp_hex:
                    raise ResearchError(
                        f"Inconsistent expected SHA-256 for repeated locator {loc_path}"
                    )
                continue
            actual_hex, n_bytes = stream_file_sha256(loc_path, chunk_bytes=chunk_bytes)
            if actual_hex != exp_hex:
                raise ResearchError(
                    f"Source file SHA-256 mismatch for {loc_path}: "
                    f"got {actual_hex}, expected {exp_hex}"
                )
            seen_files[str(loc_path)] = actual_hex
            verified_files += 1
            verified_bytes += n_bytes

    return SourceManifestVerification(
        manifest_path=str(active),
        manifest_sha256=active_sha,
        sealed_manifest_path=sealed_str,
        sealed_manifest_sha256=sealed_sha,
        expected_manifest_sha256=norm_expected,
        entries_checked=len(entries),
        verified_file_count=verified_files,
        verified_bytes=verified_bytes,
        locator_checksums_verified=verify_locator_checksums,
    )


@dataclass(frozen=True, slots=True)
class R5ResourcePolicy:
    """R5 Ordinary live resource admission thresholds for heavy offline materialization."""

    min_mem_available_mib: float = 640.0
    swap_required_below_mem_mib: float = 1200.0
    min_swap_free_mib: float = 512.0
    max_psi_some_avg10: float = 20.0
    max_psi_full_avg10: float = 5.0
    max_process_rss_mib: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "min_mem_available_mib": self.min_mem_available_mib,
            "swap_required_below_mem_mib": self.swap_required_below_mem_mib,
            "min_swap_free_mib": self.min_swap_free_mib,
            "max_psi_some_avg10": self.max_psi_some_avg10,
            "max_psi_full_avg10": self.max_psi_full_avg10,
            "max_process_rss_mib": self.max_process_rss_mib,
        }


@dataclass(frozen=True, slots=True)
class ResourceSnapshot:
    """Observed host memory, swap, PSI pressure, and process RSS telemetry."""

    mem_available_mib: float
    swap_free_mib: float
    process_rss_mib: float
    process_peak_rss_mib: float
    psi_some_avg10: float | None
    psi_full_avg10: float | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "mem_available_mib": round(self.mem_available_mib, 2),
            "swap_free_mib": round(self.swap_free_mib, 2),
            "process_rss_mib": round(self.process_rss_mib, 2),
            "process_peak_rss_mib": round(self.process_peak_rss_mib, 2),
            "psi_some_avg10": None if self.psi_some_avg10 is None else round(self.psi_some_avg10, 3),
            "psi_full_avg10": None if self.psi_full_avg10 is None else round(self.psi_full_avg10, 3),
        }


def _read_proc_meminfo_kib(proc_meminfo: Path = Path("/proc/meminfo")) -> dict[str, int]:
    values: dict[str, int] = {}
    for line in proc_meminfo.read_text(encoding="utf-8").splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        tokens = rest.strip().split()
        if tokens and tokens[0].isdigit():
            values[key.strip()] = int(tokens[0])
    return values


def _read_proc_psi_memory(
    proc_psi: Path = Path("/proc/pressure/memory"),
) -> tuple[float | None, float | None]:
    if not proc_psi.is_file():
        return None, None
    some_avg10: float | None = None
    full_avg10: float | None = None
    for line in proc_psi.read_text(encoding="utf-8").splitlines():
        parts = line.strip().split()
        if not parts:
            continue
        kind = parts[0]
        metrics = {m[1]: float(m[2]) for m in _PSI_METRIC_RE.finditer(line)}
        if kind == "some" and "avg10" in metrics:
            some_avg10 = metrics["avg10"]
        elif kind == "full" and "avg10" in metrics:
            full_avg10 = metrics["avg10"]
    return some_avg10, full_avg10


def _read_process_vm_rss_mib(proc_status: Path = Path("/proc/self/status")) -> float:
    if proc_status.is_file():
        for line in proc_status.read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                tokens = line.split()
                if len(tokens) >= 2 and tokens[1].isdigit():
                    return float(int(tokens[1]) / 1024.0)
    return float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0)


def sample_resource_snapshot(
    *,
    proc_meminfo: Path = Path("/proc/meminfo"),
    proc_psi: Path = Path("/proc/pressure/memory"),
    proc_status: Path = Path("/proc/self/status"),
) -> ResourceSnapshot:
    """Capture a lightweight live snapshot of host memory, swap, PSI, and current process RSS."""
    meminfo = _read_proc_meminfo_kib(proc_meminfo)
    mem_avail_mib = float(meminfo.get("MemAvailable", 0) / 1024.0)
    swap_free_mib = float(meminfo.get("SwapFree", 0) / 1024.0)
    psi_some, psi_full = _read_proc_psi_memory(proc_psi)
    rss_mib = _read_process_vm_rss_mib(proc_status)
    peak_rss_mib = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0)
    return ResourceSnapshot(
        mem_available_mib=mem_avail_mib,
        swap_free_mib=swap_free_mib,
        process_rss_mib=rss_mib,
        process_peak_rss_mib=peak_rss_mib,
        psi_some_avg10=psi_some,
        psi_full_avg10=psi_full,
    )


def evaluate_r5_resource_admission(
    snapshot: ResourceSnapshot,
    policy: R5ResourcePolicy | None = None,
) -> ResourceSnapshot:
    """Validate a live ResourceSnapshot against R5 Ordinary admission gates."""
    pol = policy or R5ResourcePolicy()
    if snapshot.mem_available_mib < pol.min_mem_available_mib:
        raise ResourceAdmissionError(
            f"R5 admission blocked: MemAvailable={snapshot.mem_available_mib:.1f} MiB "
            f"< {pol.min_mem_available_mib:.1f} MiB"
        )
    if snapshot.mem_available_mib < pol.swap_required_below_mem_mib:
        if snapshot.swap_free_mib < pol.min_swap_free_mib:
            raise ResourceAdmissionError(
                f"R5 admission blocked: MemAvailable={snapshot.mem_available_mib:.1f} MiB "
                f"(< {pol.swap_required_below_mem_mib:.1f} MiB) and "
                f"SwapFree={snapshot.swap_free_mib:.1f} MiB < {pol.min_swap_free_mib:.1f} MiB"
            )
        if (
            snapshot.psi_some_avg10 is not None
            and snapshot.psi_some_avg10 > pol.max_psi_some_avg10
        ):
            raise ResourceAdmissionError(
                f"R5 admission blocked: sustained memory pressure "
                f"(psi_some_avg10={snapshot.psi_some_avg10:.2f} > {pol.max_psi_some_avg10:.2f})"
            )
        if (
            snapshot.psi_full_avg10 is not None
            and snapshot.psi_full_avg10 > pol.max_psi_full_avg10
        ):
            raise ResourceAdmissionError(
                f"R5 admission blocked: sustained full memory stall "
                f"(psi_full_avg10={snapshot.psi_full_avg10:.2f} > {pol.max_psi_full_avg10:.2f})"
            )
    if (
        pol.max_process_rss_mib is not None
        and snapshot.process_rss_mib > pol.max_process_rss_mib
    ):
        raise ResourceAdmissionError(
            f"R5 admission blocked: process RSS={snapshot.process_rss_mib:.1f} MiB "
            f"> cap {pol.max_process_rss_mib:.1f} MiB"
        )
    return snapshot


def check_r5_resource_admission(policy: R5ResourcePolicy | None = None) -> ResourceSnapshot:
    """Sample live host resources and fail closed if R5 Ordinary gates are violated."""
    return evaluate_r5_resource_admission(sample_resource_snapshot(), policy=policy)


@dataclass(frozen=True, slots=True)
class HeavyLockInfo:
    """Inode-level metadata for an acquired exclusive flock heavy lock."""

    lock_path: str
    inode: int
    device: int
    uid: int
    mode_octal: str
    nlink: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "lock_path": self.lock_path,
            "inode": self.inode,
            "device": self.device,
            "uid": self.uid,
            "mode_octal": self.mode_octal,
            "nlink": self.nlink,
        }


@contextmanager
def exclusive_heavy_lock(
    lock_path: Path | str,
    *,
    blocking: bool = True,
) -> Iterator[HeavyLockInfo]:
    """Acquire an exclusive ``fcntl.flock`` on the actual lock-file inode and release safely."""
    target = local_path(lock_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(target), os.O_RDWR | os.O_CREAT, 0o600)
    locked = False
    try:
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(fd, flags)
            locked = True
        except BlockingIOError as exc:
            raise ResearchError(
                f"Shared heavy lock is currently held by another process: {target}"
            ) from exc

        st = os.fstat(fd)
        info = HeavyLockInfo(
            lock_path=str(target),
            inode=int(st.st_ino),
            device=int(st.st_dev),
            uid=int(st.st_uid),
            mode_octal=oct(stat.S_IMODE(st.st_mode)),
            nlink=int(st.st_nlink),
        )
        yield info
    finally:
        if locked:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
