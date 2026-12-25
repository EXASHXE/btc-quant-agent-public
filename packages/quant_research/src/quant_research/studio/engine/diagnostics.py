"""Canonical pooled multi-window ranking and diagnostic helpers (V4-A1)."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import numpy as np
import pandas as pd

DAY_MS = 86_400_000
BASE_3W_WINDOWS = ("B1_W1", "B1_W2", "B1_W3")
REQUIRED_TURNOVER_COLS = ("symbol", "turnover_usdt", "delta_units", "multiplier", "fill_price")


def format_variant_label(*, capped: bool = False, lag_minutes: int = 0) -> str:
    """Return an explicit label separating base runs from capped/lagged variants."""
    if lag_minutes < 0 or isinstance(lag_minutes, bool) or not isinstance(lag_minutes, int):
        raise ValueError(f"lag_minutes must be a non-negative int, got {lag_minutes!r}")
    parts: list[str] = []
    if capped:
        parts.append("capped")
    if lag_minutes > 0:
        parts.append(f"lag_{lag_minutes}m")
    return "+".join(parts) if parts else "base"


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
    rows = [
        j
        for j in jobs
        if j.get("weight_key", strategy_id) == strategy_id
        and j.get("strategy_id") == strategy_id
        and float(j.get("capital", -1)) == float(capital)
        and float(j.get("cost_bps", -1)) == float(cost_bps)
        and float(j.get("fund_mult", -1)) == float(fund_mult)
        and bool(j.get("capped", False)) is bool(capped)
        and int(j.get("lag_minutes", 0)) == int(lag_minutes)
    ]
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
            else zip(raw_series.index.astype(str).tolist(), raw_series.tolist(), strict=True)
        )
        win_vals: list[float] = []
        for d_key, val in items:
            d_str = str(d_key)
            if d_str in seen_dates:
                raise ValueError(f"{strategy_id}: overlapping date {d_str} across pooled windows")
            fval = float(val)
            if not math.isfinite(fval):
                raise ValueError(f"{strategy_id}: non-finite daily return on {d_str}")
            seen_dates.add(d_str)
            win_vals.append(fval)
        if not win_vals:
            raise ValueError(f"{strategy_id}: empty daily return series for window {wname}")
        pooled_vals.extend(win_vals)

    arr = np.asarray(pooled_vals, dtype="float64")
    if len(arr) <= 2:
        raise ValueError(f"{strategy_id}: pooled series too short ({len(arr)} days)")
    sd = float(np.std(arr, ddof=1))
    sharpe = round(float(np.mean(arr) / sd * math.sqrt(365.0)), 3) if sd > 1e-12 else 0.0
    net_pct = round(float(np.sum(arr) * 100.0), 2)
    metrics = [j["metrics"] for j in rows]
    dd_vals = [float(m["peak_dd_pct"]) for m in metrics]
    if not all(math.isfinite(x) for x in dd_vals):
        raise ValueError(f"{strategy_id}: non-finite peak_dd_pct in window metrics")
    return {
        "strategy_id": strategy_id,
        "valid": all(bool(m["valid"]) for m in metrics),
        "window": window_label,
        "windows": tuple(sorted(expected_windows)),
        "pooling": "pooled_daily_series",
        "capped": bool(capped),
        "lag_minutes": int(lag_minutes),
        "variant_label": format_variant_label(capped=capped, lag_minutes=lag_minutes),
        "n_days": len(arr),
        "sharpe": sharpe,
        "net_pct": net_pct,
        "peak_dd_pct": max(dd_vals),
        "n_fills": sum(int(m["n_fills"]) for m in metrics),
        "n_violations": sum(int(m["n_violations"]) for m in metrics),
        "n_rejections": sum(int(m["n_rejections"]) for m in metrics),
        "reconciled": all(bool(m["reconciled"]) for m in metrics),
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
    for key in ("sharpe_3w", "net_pct_sum_3w", "max_peak_dd_pct_3w"):
        if not math.isfinite(float(agg[key])):
            raise ValueError(f"{strategy_id}: non-finite aggregate {key}={agg[key]!r}")
    if bool(agg["valid_all_3w"]) != all(bool(m["valid"]) for m in metrics) or any(
        int(agg[k + "_3w"]) != sum(int(m[k]) for m in metrics)
        for k in ("n_fills", "n_violations", "n_rejections")
    ):
        raise ValueError(f"{strategy_id}: aggregate and job counts disagree")
    return {
        "strategy_id": strategy_id,
        "valid": bool(agg["valid_all_3w"]),
        "window": window_label,
        "windows": tuple(sorted(expected_windows)),
        "pooling": "pooled_daily_series",
        "capped": bool(capped),
        "lag_minutes": int(lag_minutes),
        "variant_label": format_variant_label(capped=capped, lag_minutes=lag_minutes),
        "sharpe": float(agg["sharpe_3w"]),
        "net_pct": float(agg["net_pct_sum_3w"]),
        "peak_dd_pct": float(agg["max_peak_dd_pct_3w"]),
        "n_fills": int(agg["n_fills_3w"]),
        "n_violations": int(agg["n_violations_3w"]),
        "n_rejections": int(agg["n_rejections_3w"]),
        "reconciled": all(bool(m["reconciled"]) for m in metrics),
    }


def rank_strategy_rows(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Rank valid rows by Sharpe descending while requiring explicit window/variant labels."""
    ranked: list[dict[str, Any]] = []
    for row in rows:
        if not row.get("valid"):
            continue
        sh = row.get("sharpe")
        if sh is None or not math.isfinite(float(sh)):
            continue
        window = row.get("window")
        if not isinstance(window, str) or not window:
            raise ValueError(f"ranking row missing explicit window label: {row.get('strategy_id')}")
        capped = bool(row.get("capped", False))
        lag_minutes = int(row.get("lag_minutes", 0))
        item = dict(row)
        item["sharpe"] = float(sh)
        item["window"] = window
        item["capped"] = capped
        item["lag_minutes"] = lag_minutes
        item["variant_label"] = row.get("variant_label") or format_variant_label(
            capped=capped, lag_minutes=lag_minutes
        )
        ranked.append(item)
    ranked.sort(key=lambda r: r["sharpe"], reverse=True)
    for idx, item in enumerate(ranked, start=1):
        item["rank"] = idx
    return ranked


def btc_turnover_share_pct(
    fills: pd.DataFrame | None,
    *,
    symbol: str = "BTCUSDT",
    strict: bool = True,
    tol_abs: float = 1e-6,
    tol_rel: float = 1e-9,
) -> float | None:
    """Compute validated symbol share of turnover_usdt; never returns silent 0.0 on missing schema."""
    if fills is None or fills.empty:
        return None
    missing = [c for c in REQUIRED_TURNOVER_COLS if c not in fills.columns]
    if missing:
        if strict:
            raise ValueError(f"fills missing required turnover schema columns: {missing}")
        return None
    turnover = fills["turnover_usdt"].to_numpy(dtype="float64")
    expected = np.abs(
        fills["delta_units"].to_numpy(dtype="float64")
        * fills["multiplier"].to_numpy(dtype="float64")
        * fills["fill_price"].to_numpy(dtype="float64")
    )
    if not (np.isfinite(turnover).all() and np.isfinite(expected).all()):
        raise ValueError("fills contain non-finite turnover/delta/multiplier/fill_price")
    if (turnover < 0.0).any():
        raise ValueError("fills contain negative turnover_usdt")
    tol = tol_abs + tol_rel * np.maximum(1.0, expected)
    bad = np.abs(turnover - expected) > tol
    if bad.any():
        idx = int(np.flatnonzero(bad)[0])
        raise ValueError(
            f"turnover_usdt mismatch at row {idx}: "
            f"actual={turnover[idx]} expected={expected[idx]}"
        )
    tot = float(np.sum(turnover))
    if tot <= 0.0:
        return None
    mask = (fills["symbol"] == symbol).to_numpy(dtype=bool)
    return round(100.0 * float(np.sum(turnover[mask])) / tot, 2)


def utc_close_daily_returns(
    frame: pd.DataFrame,
    *,
    ts_col: str = "close_ms",
    price_col: str = "close",
    bar_pct_col: str | None = None,
    expected_bars_per_day: int | None = 24,
) -> tuple[pd.Series, dict[str, Any]]:
    """Group returns by UTC close day (ts_ms - 1 ms) and flag any final partial UTC day."""
    if ts_col not in frame.columns:
        raise ValueError(f"missing timestamp column {ts_col!r}")
    if frame.empty:
        return pd.Series(dtype="float64"), {
            "boundary": "close_ms_minus_1_utc",
            "final_date": None,
            "final_day_partial": False,
            "final_day_last_close_ms": None,
            "final_day_bars": 0,
            "expected_bars_per_day": expected_bars_per_day,
        }
    ts = frame[ts_col].to_numpy(dtype="int64")
    if not np.all(ts > 0):
        raise ValueError(f"{ts_col} must be positive epoch ms")
    days = pd.to_datetime(ts - 1, unit="ms", utc=True).floor("D")
    if bar_pct_col is not None:
        if bar_pct_col not in frame.columns:
            raise ValueError(f"missing return column {bar_pct_col!r}")
        daily = frame[bar_pct_col].astype("float64").groupby(days).sum().sort_index()
    else:
        if price_col not in frame.columns:
            raise ValueError(f"missing price column {price_col!r}")
        ordered = frame.assign(_day=days).sort_values(ts_col)
        daily_close = ordered.groupby("_day")[price_col].last().astype("float64").sort_index()
        daily = daily_close.pct_change().dropna()

    day_counts = pd.Series(1, index=days).groupby(days).sum().sort_index()
    last_day = day_counts.index[-1]
    last_day_bars = int(day_counts.iloc[-1])
    last_close_ms = int(np.max(ts))
    partial_by_end = (last_close_ms % DAY_MS) != 0
    partial_by_count = expected_bars_per_day is not None and last_day_bars < expected_bars_per_day
    meta = {
        "boundary": "close_ms_minus_1_utc",
        "final_date": last_day.strftime("%Y-%m-%d"),
        "final_day_partial": bool(partial_by_end or partial_by_count),
        "final_day_last_close_ms": last_close_ms,
        "final_day_bars": last_day_bars,
        "expected_bars_per_day": expected_bars_per_day,
    }
    return daily, meta


def align_btc_and_portfolio_daily(
    btc_bars: pd.DataFrame,
    portfolio_mtm: pd.DataFrame,
    *,
    btc_ts_col: str = "decision_ms",
    btc_price_col: str = "close",
    portfolio_ts_col: str = "close_ms",
    portfolio_ret_col: str = "bar_pct",
    expected_bars_per_day: int | None = 24,
) -> tuple[pd.Series, pd.Series, dict[str, Any]]:
    """Align BTC and portfolio daily returns onto the exact same close_ms - 1 UTC day boundary."""
    btc_daily, btc_meta = utc_close_daily_returns(
        btc_bars,
        ts_col=btc_ts_col,
        price_col=btc_price_col,
        expected_bars_per_day=expected_bars_per_day,
    )
    port_daily, port_meta = utc_close_daily_returns(
        portfolio_mtm,
        ts_col=portfolio_ts_col,
        bar_pct_col=portfolio_ret_col,
        expected_bars_per_day=expected_bars_per_day,
    )
    common = btc_daily.index.intersection(port_daily.index)
    return (
        btc_daily.loc[common],
        port_daily.loc[common],
        {
            "boundary": "close_ms_minus_1_utc",
            "btc": btc_meta,
            "portfolio": port_meta,
            "n_common_days": len(common),
        },
    )


def compare_fees_and_netting(
    portfolio_metrics: Mapping[str, Any],
    standalone_sleeves: Sequence[Mapping[str, Any]],
    *,
    matched_unnetted_metrics: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Separate standalone-sum fee comparisons from matched-size unnetted netting savings."""
    pf_fills = int(portfolio_metrics["n_fills"])
    pf_fees = float(portfolio_metrics["fees_usdt"])
    sum_fills = sum(int(s["n_fills"]) for s in standalone_sleeves)
    sum_fees = sum(float(s["fees_usdt"]) for s in standalone_sleeves)
    standalone = {
        "comparison_type": "standalone_sum_unmatched",
        "note": "Includes sizing, allocation, and latching effects; not pure netting savings.",
        "n_sleeves": len(standalone_sleeves),
        "standalone_sum_fills": sum_fills,
        "standalone_sum_fees_usdt": round(sum_fees, 2),
        "portfolio_fills": pf_fills,
        "portfolio_fees_usdt": round(pf_fees, 2),
        "fill_reduction_pct": round((1.0 - pf_fills / sum_fills) * 100.0, 2) if sum_fills > 0 else None,
        "fee_reduction_pct": round((1.0 - pf_fees / sum_fees) * 100.0, 2) if sum_fees > 0.0 else None,
    }
    matched: dict[str, Any] | None = None
    if matched_unnetted_metrics is not None:
        for field in ("capital", "allocation_digest"):
            if (
                field in portfolio_metrics
                and field in matched_unnetted_metrics
                and portfolio_metrics[field] != matched_unnetted_metrics[field]
            ):
                raise ValueError(
                    f"matched_unnetted_metrics {field} mismatch: "
                    f"portfolio={portfolio_metrics[field]!r} "
                    f"unnetted={matched_unnetted_metrics[field]!r}"
                )
        un_fills = int(matched_unnetted_metrics["n_fills"])
        un_fees = float(matched_unnetted_metrics["fees_usdt"])
        matched = {
            "comparison_type": "matched_size_unnetted",
            "unnetted_fills": un_fills,
            "unnetted_fees_usdt": round(un_fees, 2),
            "portfolio_fills": pf_fills,
            "portfolio_fees_usdt": round(pf_fees, 2),
            "fill_savings": un_fills - pf_fills,
            "fill_savings_pct": round((1.0 - pf_fills / un_fills) * 100.0, 2) if un_fills > 0 else None,
            "fee_savings_usdt": round(un_fees - pf_fees, 2),
            "fee_savings_pct": round((1.0 - pf_fees / un_fees) * 100.0, 2) if un_fees > 0.0 else None,
        }
    return {
        "standalone_sum_comparison": standalone,
        "matched_unnetted_netting": matched,
        "pure_netting_available": matched is not None,
    }


def summarize_jobs_payload(
    jobs: Sequence[Mapping[str, Any]],
    *,
    exposure_limit: float | None = None,
) -> dict[str, Any]:
    """Compute counts, guard causes, peak exposure, first breach, and max breach directly from jobs."""
    valid_jobs = 0
    invalid_jobs = 0
    error_jobs = 0
    total_rejections = 0
    total_violations = 0
    total_breach_bars = 0
    guard_triggers: Counter[str] = Counter()
    missing_marks_only_jobs: list[str] = []

    peak_exposure: dict[str, Any] | None = None
    first_breach: dict[str, Any] | None = None
    max_breach: dict[str, Any] | None = None

    for job in jobs:
        jid = str(job.get("job_id", ""))
        if job.get("error"):
            error_jobs += 1
            continue
        m = job.get("metrics") or {}
        if m.get("valid"):
            valid_jobs += 1
        else:
            invalid_jobs += 1
        total_rejections += int(m.get("n_rejections", 0))
        total_violations += int(m.get("n_violations", 0))
        total_breach_bars += int(m.get("n_breach_bars", 0))

        v_codes = job.get("violation_codes")
        if isinstance(v_codes, Mapping):
            for code, count in v_codes.items():
                guard_triggers[str(code)] += int(count)
            nonzero = {str(k) for k, v in v_codes.items() if int(v) > 0}
            if nonzero == {"MISSING_HELD_EXTREMA"}:
                missing_marks_only_jobs.append(jid)
        elif isinstance(m.get("violation_codes"), Mapping):
            for code, count in m["violation_codes"].items():
                guard_triggers[str(code)] += int(count)
            nonzero = {str(k) for k, v in m["violation_codes"].items() if int(v) > 0}
            if nonzero == {"MISSING_HELD_EXTREMA"}:
                missing_marks_only_jobs.append(jid)

        exp_val = m.get("peak_exposure")
        exp_ts = m.get("peak_exposure_ms")
        if exp_val is not None:
            fv = float(exp_val)
            if peak_exposure is None or fv > peak_exposure["value"]:
                peak_exposure = {"value": fv, "job_id": jid, "timestamp_ms": exp_ts}

        fb = m.get("first_breach")
        if isinstance(fb, Mapping) and fb.get("timestamp_ms") is not None and fb.get("value") is not None:
            cand_first = {
                "value": float(fb["value"]),
                "job_id": jid,
                "timestamp_ms": int(fb["timestamp_ms"]),
            }
            if first_breach is None or cand_first["timestamp_ms"] < first_breach["timestamp_ms"]:
                first_breach = cand_first
        elif exposure_limit is not None and exp_val is not None and float(exp_val) > exposure_limit and exp_ts is not None:
            cand_first = {"value": float(exp_val), "job_id": jid, "timestamp_ms": int(exp_ts)}
            if first_breach is None or cand_first["timestamp_ms"] < first_breach["timestamp_ms"]:
                first_breach = cand_first

        if exposure_limit is not None and exp_val is not None and float(exp_val) > exposure_limit:
            cand_max = {"value": float(exp_val), "job_id": jid, "timestamp_ms": exp_ts}
            if max_breach is None or cand_max["value"] > max_breach["value"]:
                max_breach = cand_max
        mb = m.get("max_breach")
        if isinstance(mb, Mapping) and mb.get("value") is not None:
            cand_max = {
                "value": float(mb["value"]),
                "job_id": jid,
                "timestamp_ms": mb.get("timestamp_ms"),
            }
            if max_breach is None or cand_max["value"] > max_breach["value"]:
                max_breach = cand_max

    return {
        "total_jobs": len(jobs),
        "valid_jobs": valid_jobs,
        "invalid_jobs": invalid_jobs,
        "error_jobs": error_jobs,
        "total_rejections": total_rejections,
        "total_violations": total_violations,
        "total_breach_bars": total_breach_bars,
        "peak_exposure": peak_exposure,
        "first_breach": first_breach,
        "max_breach": max_breach,
        "guard_triggers": dict(sorted(guard_triggers.items())),
        "missing_marks_only_jobs": sorted(missing_marks_only_jobs),
    }


__all__ = [
    "BASE_3W_WINDOWS",
    "DAY_MS",
    "REQUIRED_TURNOVER_COLS",
    "align_btc_and_portfolio_daily",
    "btc_turnover_share_pct",
    "compare_fees_and_netting",
    "format_variant_label",
    "pool_multi_window_daily",
    "rank_strategy_rows",
    "summarize_jobs_payload",
    "utc_close_daily_returns",
    "validate_pooled_aggregate",
]
