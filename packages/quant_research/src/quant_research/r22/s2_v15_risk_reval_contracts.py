"""Shared config presets, risk/leverage diagnostics, and baseline comparators for V1.5 2.5%/5x revalidation."""

from __future__ import annotations

import json
import math
import os
import resource
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np

from .._common import ZERO, D, ResearchError
from .replay_adapter import ADVERSE_PROXY_COST, BASE_PROXY_COST, ExecutionCostSpec
from .s2_v15_exec_contracts import (
    MS_DAY,
    STUB_2026_START_MS,
    V15AssetPath,
    V15ExecutionConfig,
    make_v15_path,
)
from .s2_v15_exec_kernel import L3AccountResult

V15_RISK_REVAL_CONTRACT_VERSION = "R22-V15-RISK-REVAL-25-5X-v1"

V15_RISK_10_LEV_3 = V15ExecutionConfig(
    risk_fraction=D("0.01"),
    max_leverage=D("3.0"),
)

V15_RISK_25_LEV_5 = V15ExecutionConfig(
    risk_fraction=D("0.025"),
    max_leverage=D("5.0"),
)

RISK_REVAL_EVIDENCE_DIR = Path(
    "/root/workspace/quant/evidence/PKG-R22-V15-RISK-REVALIDATION-20261217"
)
RISK_REVAL_CACHE_DIR = RISK_REVAL_EVIDENCE_DIR / "cache_25_5x"

BASELINE_PATH_REPORT = Path(
    "/root/workspace/quant/evidence/PKG-R22-V15-PATH-20261216/path_dev_report.json"
)
BASELINE_EXIT_REPORT = Path(
    "/root/workspace/quant/evidence/PKG-R22-V15-EXIT-20261216/exit_dev_report.json"
)
BASELINE_H6R2_DIR = Path("/root/workspace/quant/evidence/PKG-R22-V15-H6R2-20261216")
BASELINE_SHARED_X0_DIR = Path("/root/workspace/quant/evidence/PKG-R22-V15-SHARED-X0-20261216")

REQUIRED_SINGLE_THREAD_ENVS: tuple[str, ...] = (
    "OPENBLAS_NUM_THREADS",
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "ARROW_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
)
MIN_MEM_AVAILABLE_MIB = 640.0


def enforce_r5_host_env() -> None:
    """Enforce R5 8 GB WSL single-thread BLAS/OMP/Arrow and offline-only guards."""
    if os.environ.get("TRADE_MODE") != "DISABLED":
        raise ResearchError("Risk revalidation must run offline with TRADE_MODE=DISABLED")
    bad = [k for k in REQUIRED_SINGLE_THREAD_ENVS if os.environ.get(k) != "1"]
    if bad:
        raise ResearchError(
            f"R5 host protection requires single-thread env vars set to '1'; invalid/missing: {bad}"
        )


def read_mem_available_mib() -> float | None:
    """Read Linux MemAvailable in MiB from /proc/meminfo."""
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None
    for line in meminfo.read_text(encoding="utf-8").splitlines():
        if line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2:
                return float(parts[1]) / 1024.0
    return None


def check_host_memory(min_mib: float = MIN_MEM_AVAILABLE_MIB) -> float | None:
    """Assert host MemAvailable >= min_mib before heavy shard execution."""
    avail = read_mem_available_mib()
    if avail is not None and avail < min_mib:
        raise ResearchError(
            f"R5 host memory guard tripped: MemAvailable={avail:.1f} MiB < {min_mib:.1f} MiB"
        )
    return avail


def peak_rss_mib() -> float:
    """Return process peak RSS in MiB."""
    return round(float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) / 1024.0, 2)


def write_json_strict(path: Path, payload: Any) -> None:
    """Write JSON atomically with allow_nan=False."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def cost_spec_by_name(cost_name: str) -> ExecutionCostSpec:
    if cost_name == "BASE_PROXY":
        return BASE_PROXY_COST
    if cost_name == "ADVERSE_PROXY":
        return ADVERSE_PROXY_COST
    raise ResearchError(f"Unsupported cost_name: {cost_name!r}")


def return_to_dd_ratio(net_return: float | None, max_drawdown: float | None) -> float | None:
    """Compute finite net_return / max_drawdown ratio (None if max_drawdown <= 0)."""
    if net_return is None or max_drawdown is None:
        return None
    if not (math.isfinite(net_return) and math.isfinite(max_drawdown)) or max_drawdown <= 1e-12:
        return None
    return float(net_return / max_drawdown)


def stub_2026_drawdown_from_daily_nav(
    daily_nav: Sequence[tuple[int, float]],
    *,
    stub_start_ms: int = STUB_2026_START_MS,
) -> float | None:
    """Compute max drawdown over the Jan-Apr 2026 stub [2026-01-01, end) from daily NAV series."""
    if not daily_nav:
        return None
    stub_day_lo = stub_start_ms // MS_DAY
    pre_nav = [nav for day_id, nav in daily_nav if day_id < stub_day_lo]
    stub_nav = [nav for day_id, nav in daily_nav if day_id >= stub_day_lo]
    if not stub_nav:
        return None
    peak = pre_nav[-1] if pre_nav else stub_nav[0]
    max_dd = 0.0
    for nav in stub_nav:
        if nav > peak:
            peak = nav
        elif peak > 0.0:
            dd = 1.0 - nav / peak
            max_dd = max(max_dd, dd)
    return float(max_dd)


def summarize_l3_risk_diagnostics(
    l3_res: L3AccountResult,
    *,
    path: V15AssetPath | None = None,
    config: V15ExecutionConfig = V15_RISK_25_LEV_5,
) -> dict[str, Any]:
    """Compute leverage, capacity, margin, liquidation, Return/DD, and 2026 stub diagnostics for one L3 run."""
    resolved_path = path or make_v15_path(
        l3_res.asset,
        cost=cost_spec_by_name(l3_res.cost_name),
        config=config,
    )
    cfg = resolved_path.config
    max_lev_f = float(cfg.max_leverage)
    risk_frac_d = cfg.risk_fraction

    filled_trades = [t for t in l3_res.trades if t.filled]
    leverages: list[float] = []
    cap_bound_count = 0
    cap_clipped_count = 0
    forced_count = 0

    for t in filled_trades:
        if t.budget <= ZERO or t.entry_vwap is None:
            continue
        pre_nav = t.budget / risk_frac_d
        if pre_nav <= ZERO:
            continue
        lev = float(t.filled_qty * t.entry_vwap / pre_nav)
        leverages.append(lev)

        if t.capacity_clipped:
            cap_clipped_count += 1
        if "FORCED" in t.exit_reason:
            forced_count += 1

        # Exact leverage-cap binding check on planned_qty vs risk-budget qty
        if t.entry_ref is not None and t.stop is not None and t.planned_qty > ZERO:
            quote_ref, _ = resolved_path.execution.quote(t.entry_ref, t.side)
            stop_dist = abs(quote_ref - t.stop)
            if stop_dist > ZERO:
                risk_qty = t.budget / stop_dist
                planned_lev = float(t.planned_qty * t.entry_ref / pre_nav)
                if t.planned_qty < risk_qty * Decimal("0.999") and planned_lev >= max_lev_f * 0.95:
                    cap_bound_count += 1

    rej_counts = Counter(
        t.unsupported_reason for t in l3_res.trades if t.unsupported_reason is not None
    )
    n_filled = len(filled_trades)
    if leverages:
        arr_lev = np.asarray(leverages, dtype=np.float64)
        lev_stats: dict[str, float | int | None] = {
            "n": len(leverages),
            "mean": float(np.mean(arr_lev)),
            "median": float(np.median(arr_lev)),
            "p90": float(np.percentile(arr_lev, 90)),
            "max": float(np.max(arr_lev)),
            "at_cap_count": cap_bound_count,
            "at_cap_rate": float(cap_bound_count / n_filled),
        }
    else:
        lev_stats = {
            "n": 0,
            "mean": None,
            "median": None,
            "p90": None,
            "max": None,
            "at_cap_count": 0,
            "at_cap_rate": None,
        }

    m = l3_res.metrics
    net_ret = float(m["net_return"])
    max_dd = float(m["max_drawdown"])
    yearly = m.get("yearly_returns", {})
    stub_2026_ret = yearly.get("2026")
    stub_2026_dd = stub_2026_drawdown_from_daily_nav(l3_res.daily_nav)

    return {
        "policy": l3_res.policy_name,
        "asset": l3_res.asset,
        "cost_name": l3_res.cost_name,
        "risk_fraction": str(cfg.risk_fraction),
        "max_leverage": str(cfg.max_leverage),
        "intended_signals": m["intended_signals"],
        "admitted_signals": m["admitted_signals"],
        "displaced_signals": m["displaced_signals"],
        "filled_trades": m["filled_trades"],
        "fill_rate_of_admitted": m["fill_rate_of_admitted"],
        "fill_rate_of_intended": m["fill_rate_of_intended"],
        "capacity_clipped_count": cap_clipped_count,
        "capacity_clipped_rate": (cap_clipped_count / n_filled) if n_filled else None,
        "margin_rejections": int(rej_counts.get("REJECTED_MARGIN", 0)),
        "nonpositive_nav_rejections": int(rej_counts.get("NONPOSITIVE_NAV", 0)),
        "unsupported_reasons": dict(rej_counts),
        "forced_liquidations": forced_count,
        "insolvent": bool(m.get("insolvent", False)),
        "actual_leverage": lev_stats,
        "net_return": net_ret,
        "max_drawdown": max_dd,
        "return_to_dd": return_to_dd_ratio(net_ret, max_dd),
        "leave_best_week_out_return": float(m["leave_best_week_out_return"]),
        "mean_trade_net_r": m["mean_trade_net_r"],
        "mark_gap_exposed_count": m["mark_gap_exposed_count"],
        "yearly_returns": yearly,
        "stub_2026_return": float(stub_2026_ret) if stub_2026_ret is not None else None,
        "stub_2026_max_drawdown": stub_2026_dd,
        "stub_2026_return_to_dd": return_to_dd_ratio(stub_2026_ret, stub_2026_dd),
        "exit_reasons": m["exit_reasons"],
    }


def extract_baseline_l3_summary(metrics: dict[str, Any]) -> dict[str, Any]:
    """Extract comparable 1%/3x L3 summary fields from stored baseline JSON metrics."""
    net_ret = float(metrics["net_return"])
    max_dd = float(metrics["max_drawdown"])
    yearly = metrics.get("yearly_returns", {})
    stub_2026 = yearly.get("2026")
    return {
        "risk_fraction": "0.01",
        "max_leverage": "3.0",
        "intended_signals": metrics["intended_signals"],
        "admitted_signals": metrics["admitted_signals"],
        "displaced_signals": metrics["displaced_signals"],
        "filled_trades": metrics["filled_trades"],
        "fill_rate_of_admitted": metrics["fill_rate_of_admitted"],
        "fill_rate_of_intended": metrics["fill_rate_of_intended"],
        "insolvent": bool(metrics.get("insolvent", False)),
        "net_return": net_ret,
        "max_drawdown": max_dd,
        "return_to_dd": return_to_dd_ratio(net_ret, max_dd),
        "leave_best_week_out_return": float(metrics["leave_best_week_out_return"]),
        "mean_trade_net_r": metrics["mean_trade_net_r"],
        "mark_gap_exposed_count": metrics["mark_gap_exposed_count"],
        "yearly_returns": yearly,
        "stub_2026_return": float(stub_2026) if stub_2026 is not None else None,
        "exit_reasons": metrics.get("exit_reasons", {}),
    }


def load_baseline_path_report(path: Path = BASELINE_PATH_REPORT) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_baseline_exit_report(path: Path = BASELINE_EXIT_REPORT) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_baseline_h6r2_report(h6r2_dir: Path = BASELINE_H6R2_DIR) -> dict[str, Any]:
    return json.loads((h6r2_dir / "h6r2_dev_report.json").read_text(encoding="utf-8"))


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


__all__ = [
    "BASELINE_EXIT_REPORT",
    "BASELINE_H6R2_DIR",
    "BASELINE_PATH_REPORT",
    "BASELINE_SHARED_X0_DIR",
    "MIN_MEM_AVAILABLE_MIB",
    "RISK_REVAL_CACHE_DIR",
    "RISK_REVAL_EVIDENCE_DIR",
    "V15_RISK_10_LEV_3",
    "V15_RISK_25_LEV_5",
    "V15_RISK_REVAL_CONTRACT_VERSION",
    "check_host_memory",
    "cost_spec_by_name",
    "enforce_r5_host_env",
    "extract_baseline_l3_summary",
    "load_baseline_exit_report",
    "load_baseline_h6r2_report",
    "load_baseline_path_report",
    "peak_rss_mib",
    "return_to_dd_ratio",
    "stub_2026_drawdown_from_daily_nav",
    "summarize_l3_risk_diagnostics",
    "utc_now_iso",
    "write_json_strict",
]
