"""Frozen DEV scope, approved tickets and R5 shard accounting for Q4."""

import hashlib
import json
import time
from pathlib import Path

import numpy as np

from .s2_v15_exec_contracts import (
    ADVERSE_PROXY_COST,
    BASE_PROXY_COST,
    DEV_CUTOFF_MS,
    OOS_START_MS,
    V15_PURGE_MS,
    make_v15_path,
)
from .s2_v15_exec_tape import build_clock_grid_4h, load_dev_tape
from .s2_v15_exit_eval import OOS_FULL_DAY_END_EXCL_MS, collect_needed_adaptive_pairs
from .s2_v15_exit_streams import build_asset_streams
from .s2_v15_risk_reval_contracts import (
    RISK_REVAL_CACHE_DIR,
    V15_RISK_25_LEV_5,
    check_host_memory,
    enforce_r5_host_env,
    peak_rss_mib,
)
from .s2_v15_risk_reval_exit import _build_m2_cont_rej_vector

OUT = Path("/root/workspace/quant/evidence/PKG-R22-V15-CONT-20261217")
ASSETS = ("ETHUSDT", "BTCUSDT", "SOLUSDT")
COSTS = ("BASE_PROXY", "ADVERSE_PROXY")
AGES = (4, 8, 12, 16, 20)
HORIZONS = (*AGES, 24)
SIDES = (1, -1)
PURGE = max(V15_PURGE_MS, 180_600_000)
ALL = "X4_ALL_CLOCK"
COND = "X4_M1_COND"
BO = "M1_PEER_UNCOND_BO"
LEADERS = ("M1_COMP_BO_Q40", "M1_COMP_BO_GV")
RULES = ("X4_LOWER", "X4_CAL", "X4_RAW")


def tracks(asset):
    if asset not in ASSETS:
        raise ValueError(asset)
    return (COND,) if asset == "SOLUSDT" else (ALL, COND)


def paths(asset):
    return [
        make_v15_path(asset, cost=c, config=V15_RISK_25_LEV_5)
        for c in (BASE_PROXY_COST, ADVERSE_PROXY_COST)
    ]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_inputs(asset):
    tracks(asset)
    cache = RISK_REVAL_CACHE_DIR / f"{asset}_0h.npz"
    meta = json.loads(cache.with_name(f"{asset}_0h_meta.json").read_text())
    if (
        meta["config"] != V15_RISK_25_LEV_5.as_dict()
        or sha(cache) != meta["sha256"]
        or meta["longest_contractual_resolution_ms"] > PURGE
    ):
        raise ValueError("Risk cache contract mismatch")
    with np.load(cache, allow_pickle=False) as f:
        x0 = dict(f)
    tape, _ = load_dev_tape(asset)
    grid = build_clock_grid_4h(tape, shift_hours=0)
    bundle = build_asset_streams(asset, tape, grid, x0)
    names = (*LEADERS, BO) + (("M3_DISLOC_FADE",) if asset == "BTCUSDT" else ())
    streams = {k: bundle.streams[k] for k in names}
    streams["M2_CONT_REJ"] = _build_m2_cont_rej_vector(asset, grid)
    return tape, grid, bundle, streams, x0


def eligible(t):
    mask = (t >= OOS_START_MS) & (t < OOS_FULL_DAY_END_EXCL_MS)
    if np.any(t[mask] + PURGE >= DEV_CUTOFF_MS):
        raise ValueError("Holdout purge violation")
    return mask


def destinations(grid, streams):
    mask = eligible(grid.time)
    pairs = collect_needed_adaptive_pairs(grid, {s: streams[s] for s in LEADERS}, mask)
    for sides in streams.values():
        pairs.update((int(r), int(sides[r])) for r in np.flatnonzero(mask & (sides != 0)))
    return pairs


def oom_count():
    return next(
        int(line.split()[1])
        for line in Path("/proc/vmstat").read_text().splitlines()
        if line.startswith("oom_kill ")
    )


def begin():
    enforce_r5_host_env()
    start = time.monotonic(), oom_count(), check_host_memory()
    OUT.mkdir(exist_ok=True)
    return start


def resources(start):
    t, kills, mem = start
    return {
        "runtime_s": round(time.monotonic() - t, 2),
        "oom_kill_delta": oom_count() - kills,
        "peak_rss_mib": peak_rss_mib(),
        "start_available_mib": mem,
        "end_available_mib": check_host_memory(),
    }
