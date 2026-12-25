"""Paired managed outcomes. Run stages under flock -x -w 180 /tmp/quant-wave-d-heavy.lock."""

import json
import time
from collections import Counter
from pathlib import Path

import numpy as np

from .s2_v15_cont_contracts import (
    ASSETS,
    PURGE,
    SIDES,
    eligible,
    load_inputs,
    oom_count,
    paths,
    resources,
    sha,
)
from .s2_v15_exec_contracts import DEV_CUTOFF_MS, MS_4H, OOS_START_MS, X3_SPEC
from .s2_v15_exec_kernel import price_adaptive_episode_fast, run_episode_lifecycle, size_v15_entry
from .s2_v15_exec_x0_cache import _assert_episode_parity
from .s2_v15_exit_eval import OOS_FULL_DAY_END_EXCL_MS
from .s2_v15_risk_reval_contracts import (
    RISK_REVAL_CACHE_DIR,
    V15_RISK_25_LEV_5,
    check_host_memory,
    enforce_r5_host_env,
    write_json_strict,
)

OUT = Path("/root/workspace/quant/evidence/PKG-R22-V15-JOINT-20261217")
CACHE = OUT / "cache_x3_25_5x"
CONFIG = V15_RISK_25_LEV_5


def begin():
    enforce_r5_host_env()
    return time.monotonic(), oom_count(), check_host_memory()


def finish(start):
    stats = resources(start)
    if stats["oom_kill_delta"] != 0:
        raise RuntimeError(stats)
    return stats


def calendar(t):
    mask = eligible(t)
    expected = np.arange(OOS_START_MS, OOS_FULL_DAY_END_EXCL_MS, MS_4H)
    if (
        len(expected) != 7284
        or expected[-1] != 1777406400000
        or PURGE != 180600000
        or not np.array_equal(t[mask], expected)
    ):
        raise ValueError("Incomplete or shifted DEV calendar")
    return mask


def aligned(grid, data):
    for key in ("time", "prior_close"):
        if not np.array_equal(data[key], getattr(grid, key)):
            raise ValueError(f"Misaligned {key}")


def paired(tape, grid, row, side, costs):
    i = int(grid.bar_idx[row])
    atr = grid.atr_4h_dec[row]
    stop, qty, _, reject = size_v15_entry(
        asset=tape.asset,
        decision_ms=int(grid.time[row]),
        perp_close=grid.prior_close_dec[row],
        mark_close=tape.mark_price(i - 1, "close", allow_perp_proxy=False),
        atr_4h=atr,
        side=side,
        nav=CONFIG.initial_cash,
        path=costs[0],
    )
    kwargs = {
        "bar_idx": i,
        "side": side,
        "atr_4h": atr,
        "exit_spec": X3_SPEC,
        "ticket_override": None if reject else (stop, qty),
        "ch12_high": grid.ch12_high_dec[row],
        "ch12_low": grid.ch12_low_dec[row],
    }
    results = [price_adaptive_episode_fast(tape, path=p, **kwargs) for p in costs]
    if results[0].planned_qty != results[1].planned_qty or results[0].stop != results[1].stop:
        raise ValueError("Ticket divergence")
    return kwargs, results


def parity(tape, costs, kwargs, results):
    for path, fast in zip(costs, results, strict=True):
        direct = run_episode_lifecycle(tape, path=path, **kwargs)
        _assert_episode_parity(fast, direct, ctx=f"{tape.asset} {fast.decision_ms} {fast.side}")


def filenames(asset):
    return CACHE / f"{asset}_x3_0h.npz", CACHE / f"{asset}_x3_0h_meta.json"


def load_cache(grid):
    path, meta = filenames(grid.asset)
    info = json.loads(meta.read_text())
    if (
        info["sha256"] != sha(path)
        or info["config"] != CONFIG.as_dict()
        or info["x0_sha256"] != sha(RISK_REVAL_CACHE_DIR / f"{grid.asset}_0h.npz")
    ):
        raise ValueError("Unverified cache")
    with np.load(path, allow_pickle=False) as f:
        data = dict(f)
    aligned(grid, data)
    return data, info


def build(asset):
    start = begin()
    tape, grid, _, _, x0 = load_inputs(asset)
    aligned(grid, x0)
    calendar(grid.time)
    costs = paths(asset)
    rows = np.flatnonzero(grid.time + PURGE < DEV_CUTOFF_MS)
    shape = (len(grid.time), 2)
    data = {
        k: np.zeros(shape, bool)
        for k in ("feasible", "filled", "stopped", "unresolved_tail", "mark_gap_exposed")
    }
    for k in ("base_net_r", "adverse_net_r", "base_gross_r"):
        data[k] = np.full(shape, np.nan)
    data.update(
        time=grid.time,
        prior_close=grid.prior_close,
        sides=np.array(SIDES),
        blocked_slots=np.zeros(shape, np.int16),
        resolution_ms=np.full(shape, -1, np.int64),
        valid=np.zeros(len(grid.time), bool),
    )
    sample = set(np.linspace(0, 2 * len(rows) - 1, 120, dtype=int))
    checks = Counter()
    for n, r in enumerate(rows):
        if n % 512 == 0:
            check_host_memory()
        for j, side in enumerate(SIDES):
            kw, results = paired(tape, grid, r, side, costs)
            b, a = results
            kind = (
                "gap"
                if b.mark_gap_exposed
                else "stop"
                if b.stopped
                else "invalidated"
                if b.exit_reason.startswith("X3_INVAL")
                else b.exit_reason
            )
            if 2 * n + j in sample or checks[kind] < 4 or x0["mark_gap_flag"][r]:
                parity(tape, costs, kw, results)
                checks[kind] += 2
            for k in (
                "feasible",
                "filled",
                "stopped",
                "blocked_slots",
                "resolution_ms",
                "mark_gap_exposed",
            ):
                data[k][r, j] = getattr(b, k)
            data["unresolved_tail"][r, j] = b.unresolved_tail or a.unresolved_tail
            if not b.unsupported_reason and not a.unsupported_reason:
                data["base_net_r"][r, j] = float(b.net_r)
                data["adverse_net_r"][r, j] = float(a.net_r)
                data["base_gross_r"][r, j] = float(b.gross_r)
            if any(e.unresolved_tail or e.resolution_ms >= grid.time[r] + PURGE for e in results):
                raise ValueError("Label exceeded purge")
        data["valid"][r] = all(
            np.isfinite(data[k][r]).all() for k in ("base_net_r", "adverse_net_r")
        )
    if not all(checks[k] for k in ("stop", "invalidated", "TIME")) or sum(checks.values()) < 200:
        raise ValueError(checks)
    if data["mark_gap_exposed"].any() and not checks["gap"]:
        raise ValueError("Missing gap parity")
    CACHE.mkdir(parents=True, exist_ok=True)
    path, meta = filenames(asset)
    np.savez_compressed(path, **data)
    info = {
        "asset": asset,
        "config": CONFIG.as_dict(),
        "sha256": sha(path),
        "x0_sha256": sha(RISK_REVAL_CACHE_DIR / f"{asset}_0h.npz"),
        "mature": len(rows),
        "valid": int(data["valid"].sum()),
        "side_order": SIDES,
        "parity": {"count": sum(checks.values()), "categories": dict(checks), "mismatches": 0},
        "resources": finish(start),
    }
    write_json_strict(meta, info)
    print(asset, info["parity"], info["resources"], flush=True)


if __name__ == "__main__":
    import sys

    for symbol in sys.argv[1:] or ASSETS:
        build(symbol)
