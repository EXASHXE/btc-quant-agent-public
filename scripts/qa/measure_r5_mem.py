#!/usr/bin/env python3
"""Pure-stdlib R5 memory & timing wrapper for heavy offline verification commands.

Samples the entire child process tree via /proc/<pid>/smaps_rollup (PSS & USS,
falling back to VmRSS from /proc/<pid>/status), host MemAvailable low-water mark
from /proc/meminfo, and kernel OOM counter delta from /proc/vmstat.

Usage:
    python3 scripts/qa/measure_r5_mem.py [--json-out <path>] [--interval-ms 100] -- <cmd...>
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_KB_TO_MB = 1024.0


def _read_mem_available_mb() -> float | None:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2:
                    return int(parts[1]) / _KB_TO_MB
    except OSError:
        return None
    return None


def _read_oom_kill_count() -> int | None:
    try:
        for line in Path("/proc/vmstat").read_text(encoding="utf-8").splitlines():
            if line.startswith("oom_kill "):
                parts = line.split()
                if len(parts) >= 2:
                    return int(parts[1])
    except (OSError, ValueError):
        return None
    return None


def _collect_tree_pids(root_pid: int) -> list[int]:
    """Return root_pid plus all live descendant PIDs by scanning /proc/<pid>/stat."""
    children_map: dict[int, list[int]] = {}
    proc = Path("/proc")
    try:
        entries = list(proc.iterdir())
    except OSError:
        return [root_pid]

    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat_text = (entry / "stat").read_text(encoding="utf-8")
            rparen = stat_text.rfind(")")
            if rparen == -1:
                continue
            fields = stat_text[rparen + 2 :].split()
            if len(fields) >= 2:
                ppid = int(fields[1])
                children_map.setdefault(ppid, []).append(pid)
        except (OSError, ValueError):
            continue

    result: list[int] = []
    stack = [root_pid]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        result.append(current)
        stack.extend(children_map.get(current, ()))
    return result


def _sample_pid_memory_kb(pid: int) -> tuple[int, int, str]:
    """Return (pss_kb, uss_kb, source) for a single PID."""
    smaps = Path(f"/proc/{pid}/smaps_rollup")
    try:
        pss = 0
        priv_clean = 0
        priv_dirty = 0
        found_any = False
        for line in smaps.read_text(encoding="utf-8").splitlines():
            if line.startswith("Pss:"):
                pss = int(line.split()[1])
                found_any = True
            elif line.startswith("Private_Clean:"):
                priv_clean = int(line.split()[1])
                found_any = True
            elif line.startswith("Private_Dirty:"):
                priv_dirty = int(line.split()[1])
                found_any = True
        if found_any:
            return pss, priv_clean + priv_dirty, "smaps_rollup"
    except (OSError, ValueError, IndexError):
        pass

    status = Path(f"/proc/{pid}/status")
    try:
        for line in status.read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                rss = int(line.split()[1])
                return rss, rss, "VmRSS"
    except (OSError, ValueError, IndexError):
        pass

    return 0, 0, "none"


def measure_command(cmd: list[str], *, interval_ms: int = 100) -> dict[str, Any]:
    interval_s = max(interval_ms, 10) / 1000.0
    mem_start = _read_mem_available_mb()
    mem_min = mem_start
    oom_start = _read_oom_kill_count()

    peak_pss_kb = 0
    peak_uss_kb = 0
    peak_vmrss_kb = 0
    peak_tree_pids = 0
    samples = 0
    smaps_samples = 0
    vmrss_samples = 0
    sources_used: set[str] = set()

    t0 = time.monotonic()
    proc = subprocess.Popen(cmd)

    def _take_sample() -> None:
        nonlocal mem_min, peak_pss_kb, peak_uss_kb, peak_vmrss_kb, peak_tree_pids
        nonlocal samples, smaps_samples, vmrss_samples
        pids = _collect_tree_pids(proc.pid)
        tree_pss = 0
        tree_uss = 0
        tree_vmrss = 0
        alive = 0
        saw_smaps = False
        saw_vmrss = False
        for pid in pids:
            pss, uss, src = _sample_pid_memory_kb(pid)
            if src != "none":
                alive += 1
                sources_used.add(src)
                if src == "smaps_rollup":
                    saw_smaps = True
                    tree_pss += pss
                    tree_uss += uss
                else:
                    saw_vmrss = True
                    tree_vmrss += pss
        if alive > 0:
            samples += 1
            if saw_smaps:
                smaps_samples += 1
                peak_pss_kb = max(peak_pss_kb, tree_pss + tree_vmrss)
                peak_uss_kb = max(peak_uss_kb, tree_uss + tree_vmrss)
            if saw_vmrss:
                vmrss_samples += 1
                peak_vmrss_kb = max(peak_vmrss_kb, tree_vmrss)
            peak_tree_pids = max(peak_tree_pids, alive)
        avail = _read_mem_available_mb()
        if avail is not None and (mem_min is None or avail < mem_min):
            mem_min = avail

    try:
        while proc.poll() is None:
            _take_sample()
            time.sleep(interval_s)
        _take_sample()
        returncode = proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        try:
            returncode = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            returncode = proc.wait()

    wall_s = time.monotonic() - t0
    mem_end = _read_mem_available_mb()
    oom_end = _read_oom_kill_count()
    oom_available = oom_start is not None and oom_end is not None
    oom_delta: int | None = (oom_end - oom_start) if oom_available else None

    pss_uss_exact = smaps_samples > 0 and vmrss_samples == 0
    peak_pss_mb: float | None = (
        round(peak_pss_kb / _KB_TO_MB, 3) if smaps_samples > 0 else None
    )
    peak_uss_mb: float | None = (
        round(peak_uss_kb / _KB_TO_MB, 3) if smaps_samples > 0 else None
    )
    peak_vmrss_fallback_mb: float | None = (
        round(peak_vmrss_kb / _KB_TO_MB, 3) if vmrss_samples > 0 else None
    )

    return {
        "command": cmd,
        "returncode": returncode,
        "wall_s": round(wall_s, 4),
        "peak_pss_mb": peak_pss_mb,
        "peak_uss_mb": peak_uss_mb,
        "peak_vmrss_fallback_mb": peak_vmrss_fallback_mb,
        "pss_uss_exact": pss_uss_exact,
        "peak_tree_pids": peak_tree_pids,
        "samples": samples,
        "sampling_source": ",".join(sorted(sources_used)) if sources_used else "none",
        "mem_available_start_mb": round(mem_start, 2) if mem_start is not None else None,
        "mem_available_min_mb": round(mem_min, 2) if mem_min is not None else None,
        "mem_available_end_mb": round(mem_end, 2) if mem_end is not None else None,
        "oom_telemetry_available": oom_available,
        "host_oom_delta": oom_delta,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Measure child process tree PSS/USS, host MemAvailable min, and OOM delta."
    )
    parser.add_argument("--json-out", type=Path, default=None, help="Path to write JSON telemetry.")
    parser.add_argument(
        "--interval-ms",
        type=int,
        default=100,
        help="Sampling interval in milliseconds (default: 100).",
    )
    parser.add_argument("command", nargs=argparse.REMAINDER, help="Command after '--'.")
    args = parser.parse_args(argv)
    cmd = list(args.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        parser.error("Expected command after '--'")
    args.command = cmd
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    report = measure_command(args.command, interval_ms=args.interval_ms)
    payload = json.dumps(report, indent=2, sort_keys=True)
    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(payload + "\n", encoding="utf-8")
    pss_txt = f"{report['peak_pss_mb']:.2f}" if report["peak_pss_mb"] is not None else "unknown"
    uss_txt = f"{report['peak_uss_mb']:.2f}" if report["peak_uss_mb"] is not None else "unknown"
    oom_txt = (
        str(report["host_oom_delta"])
        if report["host_oom_delta"] is not None
        else "unknown"
    )
    vmrss_part = (
        f" peak_vmrss_fallback_mb={report['peak_vmrss_fallback_mb']:.2f}"
        if report["peak_vmrss_fallback_mb"] is not None
        else ""
    )
    summary = (
        f"[R5-MEM] rc={report['returncode']} wall_s={report['wall_s']:.3f} "
        f"peak_pss_mb={pss_txt} peak_uss_mb={uss_txt}{vmrss_part} "
        f"mem_avail_min_mb={report['mem_available_min_mb']} "
        f"host_oom_delta={oom_txt} samples={report['samples']} "
        f"src={report['sampling_source']}"
    )
    print(summary, file=sys.stderr)
    if args.json_out is None:
        print(payload, file=sys.stderr)
    return int(report["returncode"])


if __name__ == "__main__":
    raise SystemExit(main())
