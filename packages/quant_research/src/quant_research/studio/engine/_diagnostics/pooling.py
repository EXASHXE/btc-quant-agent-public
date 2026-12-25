"""Multi-window daily pooling, upstream aggregate validation, and strategy ranking."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import numpy as np
import pandas as pd

from .validation import (
    BASE_3W_WINDOWS,
    _normalize_utc_date_key,
    _require_exact_bool,
    _require_exact_int,
    _require_finite_float,
    format_variant_label,
)


def _select_window_jobs(
    strategy_id: str,
    jobs: Sequence[Mapping[str, Any]],
    *,
    expected_windows: Sequence[str],
    capital: float,
    cost_bps: float,
    fund_mult: float,
    capped: bool,
    lag_minutes: int,
) -> list[Mapping[str, Any]]:
    target_windows = tuple(expected_windows)
    if not target_windows or len(set(target_windows)) != len(target_windows):
        raise ValueError(f"expected_windows must be non-empty and unique, got {target_windows!r}")
    cap_f = _require_finite_float(capital, "capital", minimum=0.0)
    cost_f = _require_finite_float(cost_bps, "cost_bps", minimum=0.0)
    fund_f = _require_finite_float(fund_mult, "fund_mult", minimum=0.0)
    cap_b = _require_exact_bool(capped, "capped")
    lag_i = _require_exact_int(lag_minutes, "lag_minutes", minimum=0)

    rows: list[Mapping[str, Any]] = []
    for j in jobs:
        if j.get("weight_key", strategy_id) != strategy_id or j.get("strategy_id") != strategy_id:
            continue
        j_cap = _require_finite_float(j.get("capital"), f"{strategy_id}.job.capital", minimum=0.0)
        j_cost = _require_finite_float(j.get("cost_bps"), f"{strategy_id}.job.cost_bps", minimum=0.0)
        j_fund = _require_finite_float(j.get("fund_mult"), f"{strategy_id}.job.fund_mult", minimum=0.0)
        j_capped = _require_exact_bool(j.get("capped", False), f"{strategy_id}.job.capped")
        j_lag = _require_exact_int(j.get("lag_minutes", 0), f"{strategy_id}.job.lag_minutes", minimum=0)
        if (
            j_cap == cap_f
            and j_cost == cost_f
            and j_fund == fund_f
            and j_capped is cap_b
            and j_lag == lag_i
        ):
            rows.append(j)
    found_windows = sorted(str(j.get("window_name", j.get("window", ""))) for j in rows)
    if found_windows != sorted(target_windows):
        raise ValueError(
            f"{strategy_id}: malformed window set {found_windows!r} "
            f"(expected exactly {sorted(target_windows)!r})"
        )
    return rows


def pool_multi_window_daily(
    strategy_id: str,
    jobs: Sequence[Mapping[str, Any]],
    daily_by_job_or_window: Mapping[str, Mapping[str, float] | pd.Series],
    *,
    expected_windows: Sequence[str] = BASE_3W_WINDOWS,
    window_label: str = "B1_CLEAN_WINDOWS_3W",
    capital: float = 5000,
    cost_bps: float = 10,
    fund_mult: float = 1,
    capped: bool = False,
    lag_minutes: int = 0,
) -> dict[str, Any]:
    """Pool daily returns across exact windows. Never averages disjoint-window Sharpes."""
    rows = _select_window_jobs(
        strategy_id,
        jobs,
        expected_windows=expected_windows,
        capital=capital,
        cost_bps=cost_bps,
        fund_mult=fund_mult,
        capped=capped,
        lag_minutes=lag_minutes,
    )
    pooled_vals: list[float] = []
    seen_dates: set[str] = set()
    for j in sorted(rows, key=lambda r: str(r.get("window_name", r.get("window")))):
        wname = str(j.get("window_name", j.get("window")))
        jid = j.get("job_id")
        raw_series = (
            daily_by_job_or_window[jid]
            if jid is not None and jid in daily_by_job_or_window
            else daily_by_job_or_window.get(wname)
        )
        if raw_series is None:
            raise ValueError(f"{strategy_id}: missing daily returns for window {wname}")
        items = (
            raw_series.items()
            if isinstance(raw_series, Mapping)
            else zip(raw_series.index.tolist(), raw_series.tolist(), strict=True)
        )
        win_vals: list[float] = []
        for d_key, val in items:
            d_str = _normalize_utc_date_key(d_key, strategy_id=strategy_id)
            if d_str in seen_dates:
                raise ValueError(f"{strategy_id}: overlapping date {d_str} across pooled windows")
            fval = _require_finite_float(val, f"{strategy_id}.daily_return[{d_str}]")
            seen_dates.add(d_str)
            win_vals.append(fval)
        if not win_vals:
            raise ValueError(f"{strategy_id}: empty daily return series for window {wname}")
        pooled_vals.extend(win_vals)

    arr = np.asarray(pooled_vals, dtype="float64")
    if len(arr) <= 2:
        raise ValueError(f"{strategy_id}: pooled series too short ({len(arr)} days)")
    mean_val = float(np.mean(arr))
    sd = float(np.std(arr, ddof=1))
    sum_val = float(np.sum(arr))
    if not (math.isfinite(mean_val) and math.isfinite(sd) and math.isfinite(sum_val)):
        raise ValueError(f"{strategy_id}: non-finite pooled daily statistics")
    sharpe = round(float(mean_val / sd * math.sqrt(365.0)), 3) if sd > 1e-12 else 0.0
    net_pct = round(sum_val * 100.0, 2)
    if not (math.isfinite(sharpe) and math.isfinite(net_pct)):
        raise ValueError(f"{strategy_id}: non-finite pooled sharpe/net_pct")
    metrics = [j["metrics"] for j in rows]
    dd_vals = [_require_finite_float(m["peak_dd_pct"], f"{strategy_id}.peak_dd_pct", minimum=0.0) for m in metrics]
    return {
        "strategy_id": strategy_id,
        "valid": all(_require_exact_bool(m["valid"], f"{strategy_id}.valid") for m in metrics),
        "window": window_label,
        "windows": tuple(sorted(expected_windows)),
        "pooling": "pooled_daily_series",
        "capped": capped,
        "lag_minutes": lag_minutes,
        "variant_label": format_variant_label(capped=capped, lag_minutes=lag_minutes),
        "n_days": len(arr),
        "sharpe": sharpe,
        "net_pct": net_pct,
        "peak_dd_pct": max(dd_vals),
        "n_fills": sum(_require_exact_int(m["n_fills"], f"{strategy_id}.n_fills", minimum=0) for m in metrics),
        "n_violations": sum(
            _require_exact_int(m["n_violations"], f"{strategy_id}.n_violations", minimum=0) for m in metrics
        ),
        "n_rejections": sum(
            _require_exact_int(m["n_rejections"], f"{strategy_id}.n_rejections", minimum=0) for m in metrics
        ),
        "reconciled": all(_require_exact_bool(m["reconciled"], f"{strategy_id}.reconciled") for m in metrics),
    }


def validate_pooled_aggregate(
    strategy_id: str,
    jobs: Sequence[Mapping[str, Any]],
    agg: Mapping[str, Any],
    *,
    expected_windows: Sequence[str] = BASE_3W_WINDOWS,
    window_label: str = "B1_CLEAN_WINDOWS_3W",
    capital: float = 5000,
    cost_bps: float = 10,
    fund_mult: float = 1,
    capped: bool = False,
    lag_minutes: int = 0,
) -> dict[str, Any]:
    """Validate an upstream pooled 3-window aggregate against its exact base window jobs."""
    rows = _select_window_jobs(
        strategy_id,
        jobs,
        expected_windows=expected_windows,
        capital=capital,
        cost_bps=cost_bps,
        fund_mult=fund_mult,
        capped=capped,
        lag_minutes=lag_minutes,
    )
    metrics = [j["metrics"] for j in rows]
    agg_sharpe = _require_finite_float(agg["sharpe_3w"], f"{strategy_id}.sharpe_3w")
    agg_net = _require_finite_float(agg["net_pct_sum_3w"], f"{strategy_id}.net_pct_sum_3w")
    agg_dd = _require_finite_float(
        agg["max_peak_dd_pct_3w"], f"{strategy_id}.max_peak_dd_pct_3w", minimum=0.0
    )
    agg_valid = _require_exact_bool(agg["valid_all_3w"], f"{strategy_id}.valid_all_3w")
    agg_fills = _require_exact_int(agg["n_fills_3w"], f"{strategy_id}.n_fills_3w", minimum=0)
    agg_viols = _require_exact_int(agg["n_violations_3w"], f"{strategy_id}.n_violations_3w", minimum=0)
    agg_rejs = _require_exact_int(agg["n_rejections_3w"], f"{strategy_id}.n_rejections_3w", minimum=0)

    exp_valid = all(_require_exact_bool(m["valid"], f"{strategy_id}.valid") for m in metrics)
    exp_reconciled = all(_require_exact_bool(m["reconciled"], f"{strategy_id}.reconciled") for m in metrics)
    exp_fills = sum(_require_exact_int(m["n_fills"], f"{strategy_id}.n_fills", minimum=0) for m in metrics)
    exp_viols = sum(_require_exact_int(m["n_violations"], f"{strategy_id}.n_violations", minimum=0) for m in metrics)
    exp_rejs = sum(_require_exact_int(m["n_rejections"], f"{strategy_id}.n_rejections", minimum=0) for m in metrics)
    exp_max_dd = max(
        _require_finite_float(m["peak_dd_pct"], f"{strategy_id}.peak_dd_pct", minimum=0.0) for m in metrics
    )

    if (
        agg_valid != exp_valid
        or agg_fills != exp_fills
        or agg_viols != exp_viols
        or agg_rejs != exp_rejs
        or abs(agg_dd - exp_max_dd) > 1e-6
    ):
        raise ValueError(f"{strategy_id}: aggregate and job counts/metrics disagree")
    if all("net_pct" in m for m in metrics):
        exp_net = sum(_require_finite_float(m["net_pct"], f"{strategy_id}.net_pct") for m in metrics)
        if abs(agg_net - exp_net) > 0.05:
            raise ValueError(
                f"{strategy_id}: aggregate net_pct_sum_3w={agg_net} disagrees with jobs sum={exp_net}"
            )
    return {
        "strategy_id": strategy_id,
        "valid": agg_valid,
        "window": window_label,
        "windows": tuple(sorted(expected_windows)),
        "pooling": "pooled_daily_series",
        "capped": capped,
        "lag_minutes": lag_minutes,
        "variant_label": format_variant_label(capped=capped, lag_minutes=lag_minutes),
        "sharpe": agg_sharpe,
        "net_pct": agg_net,
        "peak_dd_pct": agg_dd,
        "n_fills": agg_fills,
        "n_violations": agg_viols,
        "n_rejections": agg_rejs,
        "reconciled": exp_reconciled,
    }


def rank_strategy_rows(
    rows: Iterable[Mapping[str, Any]],
    *,
    require_same_window: bool = False,
) -> list[dict[str, Any]]:
    """Rank valid rows by Sharpe descending while requiring explicit window/variant labels."""
    ranked: list[dict[str, Any]] = []
    for row in rows:
        sid = row.get("strategy_id")
        valid = _require_exact_bool(row.get("valid", False), f"{sid}.valid")
        if not valid:
            continue
        sh = row.get("sharpe")
        if sh is None:
            continue
        if isinstance(sh, bool) or not isinstance(sh, (int, float, np.number)):
            raise ValueError(f"ranking row has non-numeric sharpe: {sid!r} -> {sh!r}")  # noqa: TRY004
        sh_f = float(sh)
        if not math.isfinite(sh_f):
            continue
        window = row.get("window")
        if not isinstance(window, str) or not window:
            raise ValueError(f"ranking row missing explicit window label: {sid}")
        capped = _require_exact_bool(row.get("capped", False), f"{sid}.capped")
        lag_minutes = _require_exact_int(row.get("lag_minutes", 0), f"{sid}.lag_minutes", minimum=0)
        raw_vlabel = row.get("variant_label")
        if raw_vlabel is not None and (not isinstance(raw_vlabel, str) or not raw_vlabel.strip()):
            raise ValueError(f"ranking row has invalid variant_label: {sid!r} -> {raw_vlabel!r}")
        item = dict(row)
        item["valid"] = True
        item["sharpe"] = sh_f
        item["window"] = window
        item["capped"] = capped
        item["lag_minutes"] = lag_minutes
        item["variant_label"] = raw_vlabel or format_variant_label(
            capped=capped, lag_minutes=lag_minutes
        )
        ranked.append(item)
    if require_same_window and len({r["window"] for r in ranked}) > 1:
        windows = sorted({r["window"] for r in ranked})
        raise ValueError(f"cannot rank rows across mismatched windows: {windows}")
    ranked.sort(key=lambda r: r["sharpe"], reverse=True)
    for idx, item in enumerate(ranked, start=1):
        item["rank"] = idx
    return ranked
