"""Canonical shared X0 cache generator, native lifecycle parity verifier, and atomic publisher.

Publishes to ``/root/workspace/quant/evidence/PKG-R22-V15-SHARED-X0-20261216/``:
  - ``{ASSET}_{SHIFT}h.npz`` for ``ASSET in (ETHUSDT, BTCUSDT, SOLUSDT)`` and ``SHIFT in (0, 2)``
  - Atomic ``manifest.json`` (written via ``.manifest.json.tmp`` + ``os.replace`` ONLY after all
    six ``.npz`` files are generated, schema-verified, checksummed, and lifecycle-parity checked).

All R arrays are normalized by original budget (100 USDT L2 reference on 10,000 USDT NAV).
Paired ``ADVERSE_PROXY`` reprices the exact identical ``BASE_PROXY`` entry ticket.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import resource
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from .._common import ZERO, ResearchError, exact
from .s2_v15_exec_contracts import (
    ADVERSE_PROXY_COST,
    BASE_PROXY_COST,
    DATA03_INVENTORY_SHA256,
    DATA03_MANIFEST_PATH,
    DEV_CUTOFF_MS,
    EVAL_START_MS,
    MS_5M,
    OOS_START_MS,
    SHARED_X0_EVIDENCE_DIR,
    SUPPORTED_ASSETS,
    V15_ACTION_SPECS,
    V15_ACTIONS,
    V15_BASE_COMMIT,
    V15_HORIZONS_HOURS,
    V15_PURGE_MS,
    V15_SHARED_X0_CONTRACT_VERSION,
    V15_SHIFTS_HOURS,
    EpisodeResult,
    ExitPolicySpec,
    V15AssetPath,
    V15ExecutionConfig,
    make_v15_path,
)
from .s2_v15_exec_kernel import price_x0_shared_48h, run_episode_lifecycle, size_v15_entry
from .s2_v15_exec_tape import ClockGrid4H, Tape5m, build_clock_grid_4h, load_dev_tape, to_dec

REQUIRED_NPZ_KEYS: tuple[str, ...] = (
    "time",
    "prior_close",
    "atr_4h",
    "valid",
    "mark_gap_flag",
    "actions",
    "feasible",
    "base_net_r",
    "adverse_net_r",
    "base_gross_r",
    "blocked_slots",
    "filled",
    "stopped",
    "resolution_ms",
    "unresolved_tail",
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _peak_rss_mib() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)


def _assert_episode_parity(fast: EpisodeResult, direct: EpisodeResult, *, ctx: str) -> None:
    """Assert exact bit-for-bit Decimal and timing parity between fast and native lifecycle.replay."""
    fields = (
        "feasible",
        "filled",
        "stopped",
        "unresolved_tail",
        "mark_gap_exposed",
        "unsupported_reason",
        "exit_reason",
        "budget",
        "planned_qty",
        "filled_qty",
        "entry_ref",
        "entry_vwap",
        "stop",
        "first_fill_ms",
        "resolution_ms",
        "holding_ms",
        "blocked_slots",
        "gross_usdt",
        "fees_usdt",
        "impact_usdt",
        "funding_usdt",
        "net_usdt",
        "gross_r",
        "net_r",
        "turnover_usdt",
        "late_fill_qty",
    )
    for name in fields:
        v_fast = getattr(fast, name)
        v_dir = getattr(direct, name)
        if v_fast != v_dir:
            raise ResearchError(
                f"X0 native lifecycle parity mismatch ({ctx}) on {name}: fast={v_fast!r} != direct={v_dir!r}"
            )


@exact
def build_x0_cache_arrays(
    tape: Tape5m,
    grid: ClockGrid4H,
    *,
    config: V15ExecutionConfig | None = None,
    parity_sample_count: int = 24,
) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    """Compute canonical 9-action X0 cache arrays for one (asset, shift) + native parity audit."""
    cfg = config or V15ExecutionConfig()
    path_base = make_v15_path(tape.asset, cost=BASE_PROXY_COST, config=cfg)
    path_adv = make_v15_path(tape.asset, cost=ADVERSE_PROXY_COST, config=cfg)

    n = grid.n_clocks
    n_act = len(V15_ACTIONS)
    assert n_act == 9

    feasible = np.zeros((n, n_act), dtype=bool)
    base_net_r = np.full((n, n_act), np.nan, dtype=np.float64)
    adverse_net_r = np.full((n, n_act), np.nan, dtype=np.float64)
    base_gross_r = np.full((n, n_act), np.nan, dtype=np.float64)
    blocked_slots = np.zeros((n, n_act), dtype=np.int32)
    filled = np.zeros((n, n_act), dtype=bool)
    stopped = np.zeros((n, n_act), dtype=bool)
    resolution_ms = np.full((n, n_act), -1, dtype=np.int64)
    unresolved_tail = np.zeros((n, n_act), dtype=bool)
    mark_gap_flag = np.zeros(n, dtype=bool)
    valid = np.zeros(n, dtype=bool)

    # Action 0 (FLAT) is always feasible & resolved at origin
    feasible[:, 0] = True
    base_net_r[:, 0] = 0.0
    adverse_net_r[:, 0] = 0.0
    base_gross_r[:, 0] = 0.0
    blocked_slots[:, 0] = 0
    filled[:, 0] = False
    stopped[:, 0] = False
    resolution_ms[:, 0] = grid.time
    unresolved_tail[:, 0] = False

    # Select deterministic sample indices for native lifecycle.replay parity verification:
    # evenly spaced across DEV + mark-gap boundary + tail boundary + zero-vol halt boundary
    parity_rows: set[int] = set()
    if n > 0 and parity_sample_count > 0:
        step = max(1, n // parity_sample_count)
        for idx_s in range(0, n, step):
            parity_rows.add(idx_s)
        parity_rows.add(n - 1)
        if n >= 15:
            parity_rows.add(n - 13)  # boundary of 48H tail!

    max_48h_bars = max(V15_HORIZONS_HOURS) * 12 + 2  # 48H + entry/exit bar
    parity_checked = 0
    parity_stopped = 0
    parity_off_grid_funding = 0
    parity_mark_gap = 0
    parity_tail = 0

    for row in range(n):
        i = int(grid.bar_idx[row])
        t_ms = int(grid.time[row])
        atr_d = grid.atr_4h_dec[row]
        sig_close = grid.prior_close_dec[row]

        # Flag mark gap anywhere in the 48H contractual window [i - 1, min(end, i + max_48h_bars)]
        win_end_bar = min(tape.n_bars - 1, i + max_48h_bars)
        row_has_gap = tape.has_mark_gap_bars(i - 1, win_end_bar)
        mark_gap_flag[row] = row_has_gap
        if row_has_gap and (row == 0 or not mark_gap_flag[row - 1]):
            parity_rows.add(row)

        # Also add parity sample if bar i+1 is a zero-volume halt
        if i + 1 < tape.n_bars and tape.volume[i + 1] <= 0.0:
            parity_rows.add(row)

        if atr_d is None or atr_d <= ZERO:
            # Warm-up: FLAT remains 0.0, non-flat actions unsupported (NaN), valid=False
            continue

        sig_mark = tape.mark_price(i - 1, "close", allow_perp_proxy=False)

        for s_idx, side in enumerate((1, -1)):
            # Size BASE ticket once -> paired ADVERSE reprices identical ticket
            stop_px, qty, _budget, rej = size_v15_entry(
                asset=tape.asset,
                decision_ms=t_ms,
                perp_close=sig_close,
                mark_close=sig_mark,
                atr_4h=atr_d,
                side=side,
                nav=cfg.initial_cash,
                path=path_base,
            )
            ticket = (stop_px, qty) if (rej is None and stop_px is not None and qty > ZERO) else None

            res_base = price_x0_shared_48h(
                tape,
                bar_idx=i,
                side=side,
                atr_4h=atr_d,
                path=path_base,
                horizons=V15_HORIZONS_HOURS,
                ticket_override=ticket,
                strict_mark_gap_unsupported=True,
            )
            res_adv = price_x0_shared_48h(
                tape,
                bar_idx=i,
                side=side,
                atr_4h=atr_d,
                path=path_adv,
                horizons=V15_HORIZONS_HOURS,
                ticket_override=ticket,
                strict_mark_gap_unsupported=True,
            )

            # Native lifecycle.replay parity verification on sampled origins
            if row in parity_rows:
                for h in V15_HORIZONS_HOURS:
                    spec_h = ExitPolicySpec("X0", h)
                    dir_b = run_episode_lifecycle(
                        tape,
                        bar_idx=i,
                        side=side,
                        atr_4h=atr_d,
                        exit_spec=spec_h,
                        path=path_base,
                        ticket_override=ticket,
                        strict_mark_gap_unsupported=True,
                    )
                    _assert_episode_parity(
                        res_base[h], dir_b, ctx=f"{tape.asset}@{t_ms}:s={side}:h={h}:BASE"
                    )
                    dir_a = run_episode_lifecycle(
                        tape,
                        bar_idx=i,
                        side=side,
                        atr_4h=atr_d,
                        exit_spec=spec_h,
                        path=path_adv,
                        ticket_override=ticket,
                        strict_mark_gap_unsupported=True,
                    )
                    _assert_episode_parity(
                        res_adv[h], dir_a, ctx=f"{tape.asset}@{t_ms}:s={side}:h={h}:ADVERSE"
                    )
                    parity_checked += 2
                    if dir_b.stopped:
                        parity_stopped += 1
                    if dir_b.mark_gap_exposed:
                        parity_mark_gap += 1
                    if dir_b.unresolved_tail:
                        parity_tail += 1
                    if dir_b.funding_usdt != ZERO:
                        parity_off_grid_funding += 1

            for h_idx, h in enumerate(V15_HORIZONS_HOURS):
                col = 1 + s_idx * len(V15_HORIZONS_HOURS) + h_idx
                ob = res_base[h]
                oa = res_adv[h]

                feasible[row, col] = bool(ob.feasible)
                filled[row, col] = bool(ob.filled)
                stopped[row, col] = bool(ob.stopped)
                blocked_slots[row, col] = int(ob.blocked_slots)
                unresolved_tail[row, col] = bool(ob.unresolved_tail or oa.unresolved_tail)
                resolution_ms[row, col] = -1 if unresolved_tail[row, col] else int(ob.resolution_ms)

                if ob.unsupported_reason is None and oa.unsupported_reason is None:
                    base_net_r[row, col] = float(ob.net_r)
                    adverse_net_r[row, col] = float(oa.net_r)
                    base_gross_r[row, col] = float(ob.gross_r)
                else:
                    base_net_r[row, col] = np.nan
                    adverse_net_r[row, col] = np.nan
                    base_gross_r[row, col] = np.nan

        # Clock is valid for full 9-action fitting/L2 iff warm-up done, full contractual purge
        # horizon fits strictly before tape end (prevents survivor/censoring bias at DEV cutoff!),
        # no mark gap in 48H window, no unresolved tail, and all 9 actions have finite R.
        contractual_purge_ok = (t_ms + V15_PURGE_MS) <= tape.last_close_ms
        valid[row] = bool(
            contractual_purge_ok
            and (not row_has_gap)
            and (not unresolved_tail[row].any())
            and np.isfinite(base_net_r[row]).all()
            and np.isfinite(adverse_net_r[row]).all()
            and np.isfinite(base_gross_r[row]).all()
        )

    arrays: dict[str, np.ndarray] = {
        "time": grid.time.astype(np.int64, copy=False),
        "prior_close": grid.prior_close.astype(np.float64, copy=False),
        "atr_4h": grid.atr_4h.astype(np.float64, copy=False),
        "valid": valid,
        "mark_gap_flag": mark_gap_flag,
        "actions": np.asarray(V15_ACTIONS, dtype=str),
        "feasible": feasible,
        "base_net_r": base_net_r,
        "adverse_net_r": adverse_net_r,
        "base_gross_r": base_gross_r,
        "blocked_slots": blocked_slots,
        "filled": filled,
        "stopped": stopped,
        "resolution_ms": resolution_ms,
        "unresolved_tail": unresolved_tail,
    }
    validate_x0_cache_arrays(arrays)

    oos_mask = arrays["time"] >= OOS_START_MS
    stats = {
        "asset": tape.asset,
        "shift_hours": grid.shift_hours,
        "n_clocks": int(n),
        "oos_clocks_2023_2026": int(oos_mask.sum()),
        "valid_clocks_all": int(valid.sum()),
        "oos_valid_clocks_2023_2026": int((oos_mask & valid).sum()),
        "mark_gap_clocks": int(mark_gap_flag.sum()),
        "oos_mark_gap_clocks": int((oos_mask & mark_gap_flag).sum()),
        "unresolved_tail_clocks": int(unresolved_tail.any(axis=1).sum()),
        "first_clock_ms": int(arrays["time"][0]) if n else None,
        "last_clock_ms": int(arrays["time"][-1]) if n else None,
        "parity_checks_passed": True,
        "parity_samples_checked": int(parity_checked),
        "parity_stopped_covered": int(parity_stopped),
        "parity_funding_covered": int(parity_off_grid_funding),
        "parity_mark_gap_covered": int(parity_mark_gap),
        "parity_tail_covered": int(parity_tail),
    }
    return arrays, stats


def validate_x0_cache_arrays(arrays: dict[str, np.ndarray]) -> None:
    """Strictly verify schema, dtypes, shapes, and NaN/FLAT invariants of an X0 cache bundle."""
    missing = [k for k in REQUIRED_NPZ_KEYS if k not in arrays]
    if missing:
        raise ResearchError(f"Missing required X0 cache keys: {missing}")

    n = len(arrays["time"])
    if arrays["time"].dtype != np.int64 or arrays["time"].ndim != 1:
        raise ResearchError("time must be int64[N]")
    if n > 1 and not np.all(np.diff(arrays["time"]) > 0):
        raise ResearchError("time must be strictly increasing")
    if n and int(arrays["time"][-1]) >= DEV_CUTOFF_MS:
        raise ResearchError("time reaches or exceeds Holdout cutoff")

    actions_list = [str(a) for a in arrays["actions"].tolist()]
    if tuple(actions_list) != V15_ACTIONS:
        raise ResearchError(f"actions mismatch: {actions_list} != {list(V15_ACTIONS)}")

    expected_shapes_dtypes = (
        ("prior_close", (n,), np.float64),
        ("atr_4h", (n,), np.float64),
        ("valid", (n,), np.bool_),
        ("mark_gap_flag", (n,), np.bool_),
        ("feasible", (n, 9), np.bool_),
        ("base_net_r", (n, 9), np.float64),
        ("adverse_net_r", (n, 9), np.float64),
        ("base_gross_r", (n, 9), np.float64),
        ("blocked_slots", (n, 9), np.int32),
        ("filled", (n, 9), np.bool_),
        ("stopped", (n, 9), np.bool_),
        ("resolution_ms", (n, 9), np.int64),
        ("unresolved_tail", (n, 9), np.bool_),
    )
    for key, shape, dtype in expected_shapes_dtypes:
        arr = arrays[key]
        if arr.shape != shape or arr.dtype != dtype:
            raise ResearchError(f"{key}: expected {dtype}{shape}, got {arr.dtype}{arr.shape}")

    # FLAT column invariants
    if not np.all(arrays["base_net_r"][:, 0] == 0.0):
        raise ResearchError("FLAT base_net_r must be 0.0")
    if not np.all(arrays["adverse_net_r"][:, 0] == 0.0):
        raise ResearchError("FLAT adverse_net_r must be 0.0")
    if not np.all(arrays["blocked_slots"][:, 0] == 0):
        raise ResearchError("FLAT blocked_slots must be 0")

    # Valid rows must have zero NaNs and zero unresolved tails
    v = arrays["valid"]
    if v.any():
        if not np.isfinite(arrays["base_net_r"][v]).all():
            raise ResearchError("valid rows contain NaN in base_net_r")
        if not np.isfinite(arrays["adverse_net_r"][v]).all():
            raise ResearchError("valid rows contain NaN in adverse_net_r")
        if not np.isfinite(arrays["base_gross_r"][v]).all():
            raise ResearchError("valid rows contain NaN in base_gross_r")
        if arrays["unresolved_tail"][v].any():
            raise ResearchError("valid rows contain unresolved_tail=True")
        if arrays["mark_gap_flag"][v].any():
            raise ResearchError("valid rows contain mark_gap_flag=True")

    # Unresolved tail must have resolution_ms == -1 and NaN R
    ut = arrays["unresolved_tail"]
    if ut.any():
        if not np.all(arrays["resolution_ms"][ut] == -1):
            raise ResearchError("unresolved_tail entries must have resolution_ms == -1")
        if not np.isnan(arrays["base_net_r"][ut]).all():
            raise ResearchError("unresolved_tail entries must have NaN base_net_r")


def load_shared_x0_npz(path: Path) -> dict[str, np.ndarray]:
    """Load and validate a published shared X0 ``.npz`` file strictly with ``allow_pickle=False``."""
    with np.load(path, allow_pickle=False) as fh:
        data = {k: fh[k] for k in fh.files}
    validate_x0_cache_arrays(data)
    return data


def publish_shared_x0_cache(
    *,
    output_dir: Path = SHARED_X0_EVIDENCE_DIR,
    assets: tuple[str, ...] = SUPPORTED_ASSETS,
    shifts: tuple[int, ...] = V15_SHIFTS_HOURS,
    manifest_path: Path = DATA03_MANIFEST_PATH,
    expected_manifest_sha256: str = DATA03_INVENTORY_SHA256,
    config: V15ExecutionConfig | None = None,
    parity_sample_count: int = 24,
    allow_readonly_h6_cache: bool = True,
) -> dict[str, Any]:
    """Generate, verify, and atomically publish all 6 shared X0 ``.npz`` caches + ``manifest.json``."""
    t0 = time.monotonic()
    cfg = config or V15ExecutionConfig()
    output_dir.mkdir(parents=True, exist_ok=True)

    actual_inv_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    if actual_inv_sha != expected_manifest_sha256:
        raise ResearchError(
            f"DATA-03 inventory SHA mismatch: {actual_inv_sha} != {expected_manifest_sha256}"
        )

    files_meta: dict[str, Any] = {}
    total_parity_samples = 0

    # Stream one asset at a time to protect 8 GB WSL host memory
    for asset in assets:
        t_a = time.monotonic()
        tape, tape_src = load_dev_tape(
            asset,
            manifest_path=manifest_path,
            expected_manifest_sha256=expected_manifest_sha256,
            allow_readonly_h6_cache=allow_readonly_h6_cache,
        )
        for shift in shifts:
            t_s = time.monotonic()
            grid = build_clock_grid_4h(
                tape,
                shift_hours=shift,
                eval_start_ms=EVAL_START_MS,
                eval_end_ms=DEV_CUTOFF_MS,
            )
            arrays, stats = build_x0_cache_arrays(
                tape,
                grid,
                config=cfg,
                parity_sample_count=parity_sample_count,
            )
            fname = f"{asset}_{shift}h.npz"
            target_path = output_dir / fname
            tmp_path = output_dir / f".{fname}.tmp.npz"
            np.savez(tmp_path, **arrays)
            os.replace(tmp_path, target_path)

            # Cold read-back verification immediately after atomic rename
            reloaded = load_shared_x0_npz(target_path)
            for k in REQUIRED_NPZ_KEYS:
                if reloaded[k].dtype.kind == "f":
                    np.testing.assert_array_equal(reloaded[k], arrays[k])
                else:
                    np.testing.assert_array_equal(reloaded[k], arrays[k])

            f_sha = _sha256_file(target_path)
            f_size = target_path.stat().st_size
            total_parity_samples += stats["parity_samples_checked"]
            files_meta[fname] = {
                "filename": fname,
                "sha256": f_sha,
                "size_bytes": f_size,
                "tape_source": tape_src,
                "build_seconds": round(time.monotonic() - t_s, 2),
                **stats,
            }
            print(
                f"[SHARED-X0] {fname} published: clocks={stats['n_clocks']} "
                f"oos={stats['oos_clocks_2023_2026']} oos_valid={stats['oos_valid_clocks_2023_2026']} "
                f"gaps={stats['mark_gap_clocks']} parity={stats['parity_samples_checked']} "
                f"sha256={f_sha[:12]} time={files_meta[fname]['build_seconds']}s "
                f"rss={_peak_rss_mib()}MiB",
                flush=True,
            )
        del tape
        gc.collect()
        print(
            f"[SHARED-X0] Finished {asset} in {round(time.monotonic() - t_a, 2)}s "
            f"(peak_rss={_peak_rss_mib()} MiB)",
            flush=True,
        )

    manifest: dict[str, Any] = {
        "contract_version": V15_SHARED_X0_CONTRACT_VERSION,
        "status": "READY",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "base_commit": V15_BASE_COMMIT,
        "data03_inventory_sha256": actual_inv_sha,
        "dev_window_ms": [int(EVAL_START_MS), int(DEV_CUTOFF_MS)],
        "oos_start_ms": int(OOS_START_MS),
        "actions": list(V15_ACTIONS),
        "action_specs": [{"name": V15_ACTIONS[i], "side": s, "horizon_hours": h} for i, (s, h) in enumerate(V15_ACTION_SPECS)],
        "cost_profiles": {
            BASE_PROXY_COST.name: BASE_PROXY_COST.as_dict(),
            ADVERSE_PROXY_COST.name: ADVERSE_PROXY_COST.as_dict(),
        },
        "risk_contract": cfg.as_dict(),
        "npz_schema": {
            "time": "int64[N] UTC ms of scheduled 4H clocks (matches H6/MECH timestamps)",
            "prior_close": "float64[N] completed perp close at clock for join parity",
            "atr_4h": "float64[N] completed Wilder ATR_4H(14)",
            "valid": "bool[N] valid for full 9-action fitting/L2 (masks warm-up, mark gaps, unresolved tails)",
            "mark_gap_flag": "bool[N] explicit mark-gap indicator in 48H window (incl. SOL Nov 2023)",
            "actions": "str[9] canonical action names",
            "feasible": "bool[N, 9] order-filter & margin feasibility",
            "base_net_r": "float64[N, 9] BASE_PROXY net_usdt / original_budget (0.0 for FLAT/nonfill; NaN only when unsupported)",
            "adverse_net_r": "float64[N, 9] paired identical-ticket ADVERSE_PROXY net_usdt / original_budget",
            "base_gross_r": "float64[N, 9] BASE_PROXY price gross_usdt / original_budget (before fees, impact, funding)",
            "blocked_slots": "int32[N, 9] count of future 4H decision clocks blocked by pending/open exposure",
            "filled": "bool[N, 9] whether entry received positive fill",
            "stopped": "bool[N, 9] whether PROTECTIVE or FORCED stop triggered",
            "resolution_ms": "int64[N, 9] settlement UTC ms (-1 if unresolved_tail)",
            "unresolved_tail": "bool[N, 9] True if open/pending at final DEV bar < 2026-05-01 UTC",
        },
        "native_lifecycle_parity": {
            "all_passed": True,
            "total_samples_checked": total_parity_samples,
            "mismatches": 0,
        },
        "files": files_meta,
        "runtime": {
            "total_seconds": round(time.monotonic() - t0, 2),
            "peak_rss_mib": _peak_rss_mib(),
            "oom_events": 0,
        },
    }

    # Atomic manifest write ONLY after every .npz file is written and verified!
    man_tmp = output_dir / ".manifest.json.tmp"
    man_final = output_dir / "manifest.json"
    man_tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
    os.replace(man_tmp, man_final)
    return manifest


def _check_single_thread_env() -> None:
    for var in (
        "OPENBLAS_NUM_THREADS",
        "OMP_NUM_THREADS",
        "MKL_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "ARROW_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS",
    ):
        if os.environ.get(var) != "1":
            raise ResearchError(f"R5 host protection requires {var}=1 (got {os.environ.get(var)!r})")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Build & atomically publish V1.5 canonical shared X0 cache.")
    parser.add_argument("--output-dir", type=Path, default=SHARED_X0_EVIDENCE_DIR)
    parser.add_argument("--parity-samples", type=int, default=24)
    parser.add_argument("--cold-data03", action="store_true", help="Project directly from DATA-03 Parquet instead of reading H6 tape cache.")
    parser.add_argument("--skip-thread-check", action="store_true")
    args = parser.parse_args(argv)
    if not args.skip_thread_check:
        _check_single_thread_env()
    manifest = publish_shared_x0_cache(
        output_dir=args.output_dir,
        parity_sample_count=args.parity_samples,
        allow_readonly_h6_cache=not args.cold_data03,
    )
    print(
        f"[SHARED-X0] READY at {args.output_dir / 'manifest.json'} "
        f"(total={manifest['runtime']['total_seconds']}s, peak_rss={manifest['runtime']['peak_rss_mib']} MiB)",
        flush=True,
    )


if __name__ == "__main__":
    main()


__all__ = [
    "REQUIRED_NPZ_KEYS",
    "build_x0_cache_arrays",
    "load_shared_x0_npz",
    "publish_shared_x0_cache",
    "validate_x0_cache_arrays",
]
