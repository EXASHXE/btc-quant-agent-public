"""Deterministic synthetic 4.4-year ETH 5m scale benchmark & R5 telemetry harness.

Outcome-free synthetic benchmark inputs ONLY — zero empirical DATA-03 reads,
zero Holdout access, zero claims about real DATA-03 opportunity counts.
"""

from __future__ import annotations

import fcntl
import json
import os
import resource
import stat
import threading
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path as FilePath
from typing import Any, Literal, Self

import numpy as np
import pandas as pd

from .._common import FUNDING_WIDTH, D, ResearchError
from .lifecycle import Terms
from .market import DEV_CUTOFF_MS, DEV_START_MS, ProjectedStream, project_memory_stream
from .replay_adapter import (
    ADVERSE_PROXY_COST,
    BASE_PROXY_COST,
    BarReplayBundle,
    IntrabarProbeOrder,
    build_bar_replay_bundle,
)
from .s2_bar_studies import EthRecoveryConfig
from .s2_h12_replay import Path
from .s2_h12_states import BAR

Density = Literal["low", "medium", "high"]

DEFAULT_LOCK_PATH = "/tmp/quant-wave-d-heavy.lock"
FULL_SCALE_BARS_4_4Y = 464_000  # ~4.41 years of 5m slots => ~928k combined perp+spot bars
DEFAULT_WARMUP_BARS = 200  # > macro_bars * macro_lookback (144)

# Synthetic benchmark-only density presets (NOT claims about real DATA-03 counts).
DENSITY_PRESETS: dict[Density, dict[str, float]] = {
    "low": {
        "cycle_bars": 240,  # ~1,100-1,400 origins @ 464k
        "pullback_prob": 0.72,
        "recovery_prob": 0.85,
        "spot_confirm_prob": 0.62,
        "overlap_prob": 0.25,
    },
    "medium": {
        "cycle_bars": 96,  # ~3,200-4,200 origins @ 464k
        "pullback_prob": 0.86,
        "recovery_prob": 0.89,
        "spot_confirm_prob": 0.66,
        "overlap_prob": 0.35,
    },
    "high": {
        "cycle_bars": 48,  # ~6,500-8,500 origins @ 464k
        "pullback_prob": 0.94,
        "recovery_prob": 0.92,
        "spot_confirm_prob": 0.70,
        "overlap_prob": 0.45,
    },
}


# ---------------------------------------------------------------------------
# R5 Ordinary Heavy Lock & Host Telemetry
# ---------------------------------------------------------------------------


def sample_host_memory() -> dict[str, Any]:
    """Read live host MemAvailable, SwapFree, memory PSI, and OOM counter."""
    meminfo: dict[str, int] = {}
    with open("/proc/meminfo", encoding="utf-8") as fh:
        for line in fh:
            parts = line.split(":")
            if len(parts) == 2:
                key = parts[0].strip()
                val_parts = parts[1].strip().split()
                if val_parts and val_parts[0].isdigit():
                    meminfo[key] = int(val_parts[0])  # KiB

    psi: dict[str, Any] = {}
    try:
        with open("/proc/pressure/memory", encoding="utf-8") as fh:
            for line in fh:
                tokens = line.strip().split()
                if not tokens:
                    continue
                kind = tokens[0]
                parsed: dict[str, float | int] = {}
                for tok in tokens[1:]:
                    if "=" in tok:
                        k, v = tok.split("=", 1)
                        parsed[k] = int(v) if k == "total" else float(v)
                psi[kind] = parsed
    except OSError:
        psi = {"unavailable": True}

    oom_kill = -1
    pswpin = -1
    pswpout = -1
    try:
        with open("/proc/vmstat", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) == 2:
                    if parts[0] == "oom_kill":
                        oom_kill = int(parts[1])
                    elif parts[0] == "pswpin":
                        pswpin = int(parts[1])
                    elif parts[0] == "pswpout":
                        pswpout = int(parts[1])
    except OSError:
        pass

    return {
        "ts_utc": datetime.now(UTC).isoformat(),
        "mem_total_mib": round(meminfo.get("MemTotal", 0) / 1024.0, 2),
        "mem_available_mib": round(meminfo.get("MemAvailable", 0) / 1024.0, 2),
        "swap_total_mib": round(meminfo.get("SwapTotal", 0) / 1024.0, 2),
        "swap_free_mib": round(meminfo.get("SwapFree", 0) / 1024.0, 2),
        "psi_memory": psi,
        "oom_kill": oom_kill,
        "pswpin": pswpin,
        "pswpout": pswpout,
    }


def sample_process_group_memory_mib(pgrp: int | None = None) -> tuple[float, float]:
    """Return ``(sum_vmrss_mib, sum_pss_mib)`` across all live processes in the process group.

    ``sum_pss_mib`` (Proportional Set Size from ``smaps_rollup``) measures actual physical
    RAM without double-counting Linux Copy-on-Write shared pages across forked workers.
    """
    target_pgrp = os.getpgrp() if pgrp is None else pgrp
    total_rss_kib = 0
    total_pss_kib = 0
    try:
        entries = os.listdir("/proc")
    except OSError:
        return 0.0, 0.0
    for name in entries:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", encoding="utf-8") as fh:
                stat_text = fh.read()
            rparen = stat_text.rfind(")")
            if rparen < 0:
                continue
            fields = stat_text[rparen + 2 :].split()
            if len(fields) < 3 or int(fields[2]) != target_pgrp:
                continue
            rss_kib = 0
            pss_kib = -1
            try:
                with open(f"/proc/{name}/smaps_rollup", encoding="utf-8") as fh:
                    for line in fh:
                        if line.startswith("Rss:"):
                            rss_kib = int(line.split()[1])
                        elif line.startswith("Pss:"):
                            pss_kib = int(line.split()[1])
                            break
            except OSError:
                pass
            if pss_kib < 0:
                with open(f"/proc/{name}/status", encoding="utf-8") as fh:
                    for line in fh:
                        if line.startswith("VmRSS:"):
                            rss_kib = int(line.split()[1])
                            break
                pss_kib = rss_kib
            total_rss_kib += rss_kib
            total_pss_kib += pss_kib
        except (OSError, ValueError, IndexError):
            continue
    return round(total_rss_kib / 1024.0, 2), round(total_pss_kib / 1024.0, 2)


def sample_process_group_rss_mib(pgrp: int | None = None) -> float:
    """Sum VmRSS (MiB) across all live processes in the target process group."""
    rss_mib, _ = sample_process_group_memory_mib(pgrp)
    return rss_mib


def verify_r5_ordinary_admission(mem_snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    """Check R5 Ordinary admission thresholds from MODEL_AND_RESOURCE_ROUTING.md §5."""
    snap = sample_host_memory() if mem_snapshot is None else mem_snapshot
    avail = float(snap["mem_available_mib"])
    swap_free = float(snap["swap_free_mib"])
    psi_full = snap.get("psi_memory", {}).get("full", {})
    psi_full_avg10 = float(psi_full.get("avg10", 0.0)) if isinstance(psi_full, dict) else 0.0
    admitted = avail >= 640.0
    reason = "ADMITTED"
    if not admitted:
        reason = f"HOLD: MemAvailable {avail:.1f} MiB < 640 MiB"
    elif avail < 1200.0 and (swap_free < 512.0 or psi_full_avg10 >= 25.0):
        admitted = False
        reason = (
            f"HOLD: MemAvailable {avail:.1f} MiB < 1200 MiB with "
            f"SwapFree {swap_free:.1f} MiB / PSI full avg10 {psi_full_avg10:.2f}"
        )
    return {
        "r5_class": "Ordinary",
        "admitted": admitted,
        "reason": reason,
        "snapshot": snap,
    }


def _verify_lock_identity(path: str, fd: int) -> dict[str, Any]:
    """Verify host-configured lock identity: root uid=0, mode 0600, regular file, nlink=1."""
    linfo = os.lstat(path)
    finfo = os.fstat(fd)
    checks = {
        "uid_is_root": linfo.st_uid == 0 and finfo.st_uid == 0,
        "mode_is_0600": stat.S_IMODE(linfo.st_mode) == 0o600
        and stat.S_IMODE(finfo.st_mode) == 0o600,
        "is_regular_file": stat.S_ISREG(linfo.st_mode) and stat.S_ISREG(finfo.st_mode),
        "nlink_is_1": linfo.st_nlink == 1 and finfo.st_nlink == 1,
        "dev_inode_match": (linfo.st_dev, linfo.st_ino) == (finfo.st_dev, finfo.st_ino),
    }
    if not all(checks.values()):
        raise ResearchError(f"R5 lock identity check failed for {path}: {checks}")
    return {
        "path": path,
        "uid": finfo.st_uid,
        "mode_octal": oct(stat.S_IMODE(finfo.st_mode)),
        "nlink": finfo.st_nlink,
        "dev": finfo.st_dev,
        "ino": finfo.st_ino,
        "checks": checks,
    }


class R5HeavyLock:
    """Context manager for host-configured exclusive heavy flock (R5 Ordinary §6)."""

    def __init__(self, path: str = DEFAULT_LOCK_PATH, *, wait_seconds: float = 180.0):
        self.path = path
        self.wait_seconds = wait_seconds
        self._fd: int | None = None
        self.identity: dict[str, Any] = {}
        self.wait_elapsed_s: float = 0.0
        self.admission: dict[str, Any] = {}

    def __enter__(self) -> Self:
        # Never create, chmod, replace, or unlink the lock file.
        fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            self.identity = _verify_lock_identity(self.path, fd)
            t0 = time.monotonic()
            deadline = t0 + self.wait_seconds
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise ResearchError(
                            f"HOLD: timed out waiting {self.wait_seconds:.0f}s for {self.path}"
                        ) from None
                    time.sleep(0.5)
            self.wait_elapsed_s = round(time.monotonic() - t0, 4)
            # Re-verify lock identity after acquisition.
            self.identity = _verify_lock_identity(self.path, fd)
            self.admission = verify_r5_ordinary_admission()
            if not self.admission["admitted"]:
                fcntl.flock(fd, fcntl.LOCK_UN)
                raise ResearchError(self.admission["reason"])
            self._fd = fd
            return self
        except Exception:
            os.close(fd)
            raise

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None


class ProcessGroupSampler:
    """Background sampler tracking peak process-group RSS and host memory pressure."""

    def __init__(self, interval_s: float = 0.15):
        self.interval_s = interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.pgrp = os.getpgrp()
        self.samples: list[dict[str, Any]] = []
        self.peak_pgrp_rss_mib: float = 0.0
        self.peak_pgrp_pss_mib: float = 0.0
        self.min_mem_available_mib: float = float("inf")
        self.min_swap_free_mib: float = float("inf")
        self.max_psi_full_avg10: float = 0.0
        self.start_mem: dict[str, Any] = {}
        self.end_mem: dict[str, Any] = {}

    def _sample_once(self) -> dict[str, Any]:
        rss, pss = sample_process_group_memory_mib(self.pgrp)
        mem = sample_host_memory()
        psi_full = mem.get("psi_memory", {}).get("full", {})
        psi_avg10 = float(psi_full.get("avg10", 0.0)) if isinstance(psi_full, dict) else 0.0
        self.peak_pgrp_rss_mib = max(self.peak_pgrp_rss_mib, rss)
        self.peak_pgrp_pss_mib = max(self.peak_pgrp_pss_mib, pss)
        self.min_mem_available_mib = min(
            self.min_mem_available_mib, float(mem["mem_available_mib"])
        )
        self.min_swap_free_mib = min(self.min_swap_free_mib, float(mem["swap_free_mib"]))
        self.max_psi_full_avg10 = max(self.max_psi_full_avg10, psi_avg10)
        point = {
            "ts_utc": mem["ts_utc"],
            "pgrp_rss_mib": rss,
            "pgrp_pss_mib": pss,
            "mem_available_mib": mem["mem_available_mib"],
            "swap_free_mib": mem["swap_free_mib"],
            "psi_full_avg10": psi_avg10,
            "oom_kill": mem["oom_kill"],
        }
        self.samples.append(point)
        return mem

    def _run(self) -> None:
        while not self._stop.wait(self.interval_s):
            self._sample_once()

    def __enter__(self) -> Self:
        self.start_mem = self._sample_once()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        self.end_mem = self._sample_once()

    def summary(self) -> dict[str, Any]:
        return {
            "pgrp": self.pgrp,
            "sample_count": len(self.samples),
            "peak_pgrp_rss_mib": round(self.peak_pgrp_rss_mib, 2),
            "peak_pgrp_pss_mib": round(self.peak_pgrp_pss_mib, 2),
            "min_mem_available_mib": round(self.min_mem_available_mib, 2),
            "min_swap_free_mib": round(self.min_swap_free_mib, 2),
            "max_psi_full_avg10": round(self.max_psi_full_avg10, 4),
            "oom_kill_before": self.start_mem.get("oom_kill", -1),
            "oom_kill_after": self.end_mem.get("oom_kill", -1),
            "oom_kill_delta": (self.end_mem.get("oom_kill", 0) - self.start_mem.get("oom_kill", 0)),
            "start_mem": self.start_mem,
            "end_mem": self.end_mem,
        }


# ---------------------------------------------------------------------------
# Deterministic Outcome-Free ~4.4-Year Synthetic ETH 5m Scale Generator
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SyntheticScaleSpec:
    n_bars: int = FULL_SCALE_BARS_4_4Y
    density: Density = "medium"
    seed: int = 20261215
    start_ms: int = DEV_START_MS
    warmup_bars: int = DEFAULT_WARMUP_BARS
    mark_gap_count: int = 16
    spot_halt_rate: float = 0.0025
    low_liq_bar_rate: float = 0.04
    off_grid_funding_count: int = 40
    label: str = "SYNTHETIC_SCALE_BENCHMARK_ONLY"


def build_16_execution_paths(
    *,
    config: EthRecoveryConfig | None = None,
    lag_ms: int = 0,
) -> tuple[Path, ...]:
    """Return the exact 16 H3 execution paths: 2 costs x 2 latencies x 2 priorities x 2 probes."""
    cfg = config or EthRecoveryConfig()
    paths: list[Path] = []
    for cost in (BASE_PROXY_COST, ADVERSE_PROXY_COST):
        for activation_ms in (1_000, 300_000):
            terms = Terms(
                tick=D("0.01"),
                lot=D("0.001"),
                initial=D("0.10"),
                maintenance=D("0.05"),
                activation_ms=activation_ms,
                cancel_ms=3_000,
            )
            for priority in ("PROTECTIVE_FIRST", "FUNDING_FIRST"):
                for probes in ("LOW_THEN_HIGH", "HIGH_THEN_LOW"):
                    paths.append(
                        Path(
                            terms=terms,
                            priority=priority,
                            probes=probes,
                            cost=cost,
                            config=cfg,
                            lag_ms=lag_ms,
                        )
                    )
    return tuple(paths)


def generate_synthetic_eth_scale_frames(
    spec: SyntheticScaleSpec,
) -> dict[str, Any]:
    """Generate deterministic, outcome-free ETH 5m perp, mark, spot, and funding DataFrames.

    Purely synthetic scale benchmark generator — NEVER reads empirical DATA-03 or Holdout.
    """
    n = spec.n_bars
    if n < 500:
        raise ResearchError("Synthetic scale workload requires at least 500 bars")
    end_ms = spec.start_ms + (n + 2) * BAR
    if end_ms > DEV_CUTOFF_MS:
        raise ResearchError(f"Synthetic timeline {end_ms} exceeds DEV_CUTOFF_MS {DEV_CUTOFF_MS}")

    preset = DENSITY_PRESETS[spec.density]
    rng = np.random.default_rng(spec.seed + {"low": 1, "medium": 2, "high": 3}[spec.density])

    open_ms = spec.start_ms + np.arange(n, dtype=np.int64) * BAR
    close_ms = open_ms + BAR

    # Pre-compute deterministic mark gaps (2-bar gaps) so pullback injection aligns cleanly
    # to post-gap 12-bar pullback block boundaries.
    mark_keep = np.ones(n, dtype=bool)
    gap_positions: list[int] = []
    if spec.mark_gap_count > 0 and n > spec.warmup_bars + 500:
        gap_starts = np.linspace(
            spec.warmup_bars + 300, n - 400, spec.mark_gap_count, dtype=np.int64
        )
        for gs in gap_starts:
            mark_keep[gs : gs + 2] = False
            gap_positions.append(int(gs))

    # Build a deterministic multi-regime ETH price trajectory with trend/pullback/recovery
    # waves so EthRecoveryConfig generates representative low/medium/high opportunity counts.
    returns = rng.normal(0.0, 0.0009, size=n)
    cycle = int(preset["cycle_bars"])
    pullback_prob = preset["pullback_prob"]
    recovery_prob = preset["recovery_prob"]
    overlap_prob = preset["overlap_prob"]

    # Macro trend regime: alternate sustained multi-day directional regimes so 12h
    # macro_lookback comfortably clears 0.5% on both long and short sides.
    regime_side = np.ones(n, dtype=np.int8)
    cur_side = 1
    r_pos = 0
    while r_pos < n:
        r_len = int(rng.integers(384, 768))
        regime_side[r_pos : min(n, r_pos + r_len)] = cur_side
        cur_side = -cur_side
        r_pos += r_len
    returns += regime_side * 0.00032

    # Inject structured 1h (12-bar) counter-trend pullbacks aligned to post-gap 12-bar
    # block boundaries, followed by diverse recovery/invalidation/expiry/overlap paths.
    gap_idx = 0
    block_origin = 0
    pb_start = 156  # after warmup macro blocks
    while pb_start + 48 < n:
        # If a mark gap falls inside [pb_start - 12, pb_start + 48], jump past it and
        # realign block_origin to the first kept bar after the gap (matching pb.clear()).
        while gap_idx < len(gap_positions) and gap_positions[gap_idx] < pb_start + 48:
            g = gap_positions[gap_idx]
            gap_idx += 1
            if g + 2 > block_origin:
                block_origin = g + 2
                pb_start = max(pb_start, block_origin + 156)
        if pb_start + 48 >= n:
            break
        # Align pb_start to an exact 12-bar multiple from block_origin.
        rem = (pb_start - block_origin) % 12
        if rem:
            pb_start += 12 - rem
        if pb_start + 48 >= n:
            break

        side = int(regime_side[pb_start])
        vol_scale = float(rng.choice([0.85, 1.0, 1.25, 1.50]))

        if rng.random() < pullback_prob:
            # Clean 1h counter-trend pullback block (~1.0-1.5 ATR).
            pb_bar_ret = -side * (0.00105 * vol_scale)
            returns[pb_start : pb_start + 12] = pb_bar_ret + rng.normal(
                0.0, 0.00016 * vol_scale, size=12
            )
            do_overlap = rng.random() < overlap_prob and pb_start + 48 < n
            if do_overlap:
                # Bars +12..+15: fast recovery above block-1 anchor (creates origin 1),
                # then bars +16..+23 pull back below bar +12 open (creates overlapping
                # setup 2 in the SAME episode_group!), then bars +24..+28 recover again.
                returns[pb_start + 12 : pb_start + 16] = side * (0.0054 * vol_scale) + rng.normal(
                    0.0, 0.00015, size=4
                )
                returns[pb_start + 16 : pb_start + 24] = -side * (0.0040 * vol_scale) + rng.normal(
                    0.0, 0.00015, size=8
                )
                rec_start = pb_start + 24
                rec_boost = 0.0064
            else:
                rec_start = pb_start + 12
                rec_boost = 0.0048

            if rng.random() < recovery_prob:
                # 5-bar recovery decisively clears pullback anchor for >=2 consecutive bars.
                returns[rec_start : rec_start + 5] = side * (rec_boost * vol_scale) + rng.normal(
                    0.0, 0.00018, size=5
                )
                outcome_draw = rng.random()
                if outcome_draw < 0.30:
                    # Strong continuation -> TARGET
                    returns[rec_start + 5 : rec_start + 24] += side * (0.0020 * vol_scale)
                elif outcome_draw < 0.62:
                    # Sharp reversal -> PROTECTIVE stop (also tests cancel race / stop)
                    returns[rec_start + 5 : rec_start + 16] -= side * (0.0028 * vol_scale)
                else:
                    # Sideways chop -> TIME (12h/24h)
                    returns[rec_start + 5 : rec_start + 36] *= 0.25
            else:
                if rng.random() < 0.55:
                    # Drop through raw stop -> INVALIDATED
                    returns[rec_start : rec_start + 6] = -side * (0.0034 * vol_scale)
                else:
                    # Stall inside range -> EXPIRED
                    returns[rec_start : rec_start + 12] *= 0.20

            step = max(36 if do_overlap else 24, ((cycle + int(rng.integers(-12, 13))) // 12) * 12)
            pb_start += step
        else:
            pb_start += 24

    # Convert returns to realistic ETH prices (~$1,600..$4,200), clipped smoothly.
    log_px = np.cumsum(returns)
    # Soft mean reversion so prices stay in a realistic ETH band over 4.4 years.
    log_px = log_px - 0.85 * pd.Series(log_px).rolling(20_000, min_periods=1).mean().to_numpy()
    raw_close = 2400.0 * np.exp(np.clip(log_px, -0.55, 0.65))
    perp_close = np.round(raw_close, 2)
    perp_open = np.empty(n, dtype=np.float64)
    perp_open[0] = np.round(2400.0, 2)
    perp_open[1:] = perp_close[:-1]

    # Intrabar wicks (include both upper and lower excursions so LOW_THEN_HIGH vs
    # HIGH_THEN_LOW probe ordering exercises distinct stop paths).
    wick_hi = np.round(np.abs(rng.normal(0.0018, 0.0016, size=n)) * perp_close, 2)
    wick_lo = np.round(np.abs(rng.normal(0.0018, 0.0016, size=n)) * perp_close, 2)
    # Inject occasional wide dual-sided volatility spikes (1.5% of bars).
    spike_mask = rng.random(n) < 0.015
    wick_hi[spike_mask] = np.round(perp_close[spike_mask] * 0.014, 2)
    wick_lo[spike_mask] = np.round(perp_close[spike_mask] * 0.014, 2)

    perp_high = np.round(np.maximum(perp_open, perp_close) + wick_hi, 2)
    perp_low = np.round(np.maximum(50.0, np.minimum(perp_open, perp_close) - wick_lo), 2)

    # Perp volume: mostly liquid (120-800 ETH), with controlled low-liquidity bars (0.15-0.8 ETH)
    # so shared conservative bar capacity triggers partial fills and cancel races!
    perp_vol = np.round(rng.uniform(120.0, 800.0, size=n), 3)
    low_liq_mask = rng.random(n) < spec.low_liq_bar_rate
    perp_vol[low_liq_mask] = np.round(rng.uniform(0.15, 1.2, size=int(low_liq_mask.sum())), 3)
    perp_qvol = np.round(perp_vol * perp_close, 2)

    # Mark prices: raw exact non-tick-grid offsets (preserving P1-01 raw mark fidelity).
    mark_offset = rng.uniform(-0.0004317, 0.0004713, size=n)
    mark_open = perp_open + mark_offset
    mark_close = perp_close + mark_offset * 0.91
    mark_high = np.maximum(np.maximum(mark_open, mark_close), perp_high + mark_offset * 0.77)
    mark_low = np.maximum(
        50.0, np.minimum(np.minimum(mark_open, mark_close), perp_low + mark_offset * 0.83)
    )

    # Spot prices & volume: closely track perp with small basis noise, occasional divergence
    # (so SPOT_CONFIRM diverges from IMMEDIATE) and controlled spot halts.
    basis = rng.normal(0.0, 0.00035, size=n)
    diverge_mask = rng.random(n) > preset["spot_confirm_prob"]
    basis[diverge_mask] += rng.choice([-0.0032, 0.0032], size=int(diverge_mask.sum()))
    spot_open = np.round(perp_open * (1.0 + basis), 4)
    spot_close = np.round(perp_close * (1.0 + basis), 4)
    spot_high = np.round(
        np.maximum(np.maximum(spot_open, spot_close), perp_high * (1.0 + basis)), 4
    )
    spot_low = np.round(
        np.maximum(50.0, np.minimum(np.minimum(spot_open, spot_close), perp_low * (1.0 + basis))),
        4,
    )
    spot_vol = np.round(rng.uniform(40.0, 400.0, size=n), 3)
    spot_qvol = np.round(spot_vol * spot_close, 2)

    # Inject deterministic spot halts (missing spot rows -> spot_missing_bar_close_ms).
    spot_keep = rng.random(n) >= spec.spot_halt_rate
    spot_keep[: spec.warmup_bars] = True

    perp_df = pd.DataFrame(
        {
            "open_ms": open_ms,
            "close_ms": close_ms,
            "open": perp_open,
            "high": perp_high,
            "low": perp_low,
            "close": perp_close,
            "volume": perp_vol,
            "quote_volume": perp_qvol,
        }
    )
    mark_df = pd.DataFrame(
        {
            "open_ms": open_ms[mark_keep],
            "close_ms": close_ms[mark_keep],
            "open": mark_open[mark_keep],
            "high": mark_high[mark_keep],
            "low": mark_low[mark_keep],
            "close": mark_close[mark_keep],
            "volume": perp_vol[mark_keep],
            "quote_volume": perp_qvol[mark_keep],
        }
    )
    spot_df = pd.DataFrame(
        {
            "open_ms": open_ms[spot_keep],
            "close_ms": close_ms[spot_keep],
            "open": spot_open[spot_keep],
            "high": spot_high[spot_keep],
            "low": spot_low[spot_keep],
            "close": spot_close[spot_keep],
            "volume": spot_vol[spot_keep],
            "quote_volume": spot_qvol[spot_keep],
        }
    )

    # Deterministic 8h UTC funding settlements + controlled off-grid collision times.
    first_close = int(close_ms[0])
    last_close = int(close_ms[-1])
    first_slot = ((first_close + FUNDING_WIDTH - 1) // FUNDING_WIDTH) * FUNDING_WIDTH
    on_grid_ft = np.arange(first_slot, last_close + 1, FUNDING_WIDTH, dtype=np.int64)
    ft_list = on_grid_ft.tolist()
    if spec.off_grid_funding_count > 0 and n > spec.warmup_bars + 500:
        og_indices = np.linspace(
            spec.warmup_bars + 150, n - 350, spec.off_grid_funding_count, dtype=np.int64
        )
        for idx in og_indices:
            # Place strictly inside bar (open_ms < ft < close_ms), distinct from on-grid times.
            cand = int(open_ms[idx]) + 15_000
            if first_close <= cand <= last_close:
                ft_list.append(cand)
    ft_arr = np.array(sorted(set(ft_list)), dtype=np.int64)
    f_rates = np.round(rng.normal(0.0001, 0.00035, size=len(ft_arr)), 6)
    funding_df = pd.DataFrame(
        {
            "funding_time_ms": ft_arr,
            "funding_rate": f_rates,
            "interval_hours": np.full(len(ft_arr), 8, dtype=np.int64),
        }
    )

    eval_start_ms = int(close_ms[spec.warmup_bars])
    eval_end_ms = int(close_ms[-1]) + 1
    return {
        "spec": spec,
        "start_ms": spec.start_ms,
        "end_ms": end_ms,
        "eval_start_ms": eval_start_ms,
        "eval_end_ms": eval_end_ms,
        "perp_df": perp_df,
        "mark_df": mark_df,
        "spot_df": spot_df,
        "funding_df": funding_df,
        "combined_perp_spot_bars": len(perp_df) + len(spot_df),
    }


def project_synthetic_streams(frames: dict[str, Any]) -> dict[str, ProjectedStream]:
    """Project synthetic in-memory DataFrames via official S1-B project_memory_stream."""
    s_ms = frames["start_ms"]
    e_ms = frames["end_ms"]
    eval_start_ms = frames["eval_start_ms"]
    warmup = frames["spec"].warmup_bars
    perp_s = project_memory_stream(
        frames["perp_df"],
        instrument="ETHUSDT",
        dataset="klines",
        frame="5m",
        market_type="perp",
        start_ms=s_ms,
        end_ms=e_ms,
        active_start_ms=eval_start_ms,
        warmup_bars=warmup,
    )
    mark_s = project_memory_stream(
        frames["mark_df"],
        instrument="ETHUSDT",
        dataset="mark_klines",
        frame="5m",
        market_type="perp",
        start_ms=s_ms,
        end_ms=e_ms,
    )
    spot_s = project_memory_stream(
        frames["spot_df"],
        instrument="ETHUSDT",
        dataset="klines",
        frame="5m",
        market_type="spot",
        start_ms=s_ms,
        end_ms=e_ms,
    )
    fund_s = project_memory_stream(
        frames["funding_df"],
        instrument="ETHUSDT",
        dataset="funding",
        frame="settlement",
        market_type="perp",
        start_ms=s_ms,
        end_ms=e_ms,
    )
    return {"perp": perp_s, "mark": mark_s, "spot": spot_s, "funding": fund_s}


def build_synthetic_scale_bundle(
    streams: dict[str, ProjectedStream],
    frames: dict[str, Any],
    *,
    intrabar_probe_order: IntrabarProbeOrder = "LOW_THEN_HIGH",
    observation_lag_ms: int = 0,
    terms: Terms | None = None,
) -> BarReplayBundle:
    """Compile projected synthetic streams into a BarReplayBundle."""
    t = terms or Terms(D("0.01"), D("0.001"), D("0.10"), D("0.05"), 1_000, 3_000)
    return build_bar_replay_bundle(
        perp_stream=streams["perp"],
        mark_stream=streams["mark"],
        spot_stream=streams["spot"],
        funding_stream=streams["funding"],
        eval_start_ms=frames["eval_start_ms"],
        eval_end_ms=frames["eval_end_ms"],
        terms=t,
        intrabar_probe_order=intrabar_probe_order,
        observation_lag_ms=observation_lag_ms,
    )


def summarize_episodes(episodes) -> dict[str, Any]:
    """Summarize synthetic episode population counts (for benchmark telemetry only)."""
    with_state = [e for e in episodes if e.state is not None]
    res_counts = Counter(e.resolution for e in with_state)
    side_counts = Counter(e.side for e in with_state)
    groups = {e.episode_group for e in with_state}
    same_bar_confirm = sum(
        1
        for e in with_state
        if e.resolution == "CONFIRMED" and e.resolved_ms == e.state.decision_ms
    )
    delayed_confirm = sum(
        1
        for e in with_state
        if e.resolution == "CONFIRMED"
        and e.resolved_ms is not None
        and e.resolved_ms > e.state.decision_ms
    )
    return {
        "total_emitted_episodes": len(episodes),
        "decision_origins": len(with_state),
        "unique_groups": len(groups),
        "overlap_ratio": round(1.0 - len(groups) / max(1, len(with_state)), 4),
        "sides": {str(k): v for k, v in sorted(side_counts.items())},
        "resolutions": dict(sorted(res_counts.items())),
        "same_bar_confirmed": same_bar_confirm,
        "delayed_confirmed": delayed_confirm,
        "spot_missing_origins": sum(1 for e in with_state if e.spot_missing),
    }


def cpu_times_snapshot() -> tuple[float, float]:
    """Return (user_s, sys_s) CPU time for self + children."""
    u_self = resource.getrusage(resource.RUSAGE_SELF)
    u_child = resource.getrusage(resource.RUSAGE_CHILDREN)
    return (
        u_self.ru_utime + u_child.ru_utime,
        u_self.ru_stime + u_child.ru_stime,
    )


def write_json(path: str | FilePath, payload: Any) -> None:
    p = FilePath(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")


__all__ = [
    "DEFAULT_LOCK_PATH",
    "DENSITY_PRESETS",
    "FULL_SCALE_BARS_4_4Y",
    "ProcessGroupSampler",
    "R5HeavyLock",
    "SyntheticScaleSpec",
    "build_16_execution_paths",
    "build_synthetic_scale_bundle",
    "cpu_times_snapshot",
    "generate_synthetic_eth_scale_frames",
    "project_synthetic_streams",
    "sample_host_memory",
    "sample_process_group_rss_mib",
    "summarize_episodes",
    "verify_r5_ordinary_admission",
    "write_json",
]
