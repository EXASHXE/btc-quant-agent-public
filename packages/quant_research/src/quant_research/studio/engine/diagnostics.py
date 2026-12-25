"""Canonical pooled multi-window ranking and diagnostic helpers (V4-A1)."""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import numpy as np
import pandas as pd

DAY_MS = 86_400_000
MIN_EPOCH_MS = 1_000_000_000_000
BASE_3W_WINDOWS = ("B1_W1", "B1_W2", "B1_W3")
REQUIRED_TURNOVER_COLS = ("symbol", "turnover_usdt", "delta_units", "multiplier", "fill_price")
_MATCHED_NETTING_REQUIRED_FIELDS = ("capital", "allocation_digest")
_MATCHED_NETTING_CONTEXT_FIELDS = (
    "capital",
    "allocation_digest",
    "window",
    "window_name",
    "cost_bps",
    "fee_bps",
    "fund_mult",
    "symbols",
    "capped",
    "lag_minutes",
    "fee_regime",
)


def _require_exact_bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{name} must be bool, got {value!r}")
    return value


def _require_exact_int(value: Any, name: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
        raise ValueError(f"{name} must be int, got {value!r}")  # noqa: TRY004
    iv = int(value)
    if minimum is not None and iv < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {iv}")
    return iv


def _require_finite_float(value: Any, name: str, *, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, np.number)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")  # noqa: TRY004
    fv = float(value)
    if not math.isfinite(fv):
        raise ValueError(f"non-finite {name}={value!r}")
    if minimum is not None and fv < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {fv}")
    return fv


def _normalize_utc_date_key(raw: Any, *, strategy_id: str) -> str:
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f"{strategy_id}: invalid daily return date key {raw!r}")
    try:
        ts = pd.Timestamp(raw)
    except Exception as exc:
        raise ValueError(f"{strategy_id}: unparseable daily return date key {raw!r}") from exc
    if pd.isna(ts):
        raise ValueError(f"{strategy_id}: NaT daily return date key {raw!r}")
    if ts.tzinfo is not None:
        ts = ts.tz_convert("UTC")
    return ts.strftime("%Y-%m-%d")


def format_variant_label(*, capped: bool = False, lag_minutes: int = 0) -> str:
    """Return an explicit label separating base runs from capped/lagged variants."""
    cap_b = _require_exact_bool(capped, "capped")
    lag_i = _require_exact_int(lag_minutes, "lag_minutes", minimum=0)
    parts: list[str] = []
    if cap_b:
        parts.append("capped")
    if lag_i > 0:
        parts.append(f"lag_{lag_i}m")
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
    if fills["symbol"].isna().any():
        raise ValueError("fills contain null symbol values")
    turnover = fills["turnover_usdt"].to_numpy(dtype="float64")
    delta_units = fills["delta_units"].to_numpy(dtype="float64")
    multiplier = fills["multiplier"].to_numpy(dtype="float64")
    fill_price = fills["fill_price"].to_numpy(dtype="float64")
    if not (
        np.isfinite(turnover).all()
        and np.isfinite(delta_units).all()
        and np.isfinite(multiplier).all()
        and np.isfinite(fill_price).all()
    ):
        raise ValueError("fills contain non-finite turnover/delta/multiplier/fill_price")
    if (multiplier <= 0.0).any() or (fill_price <= 0.0).any():
        raise ValueError("fills contain non-positive multiplier or fill_price")
    if (turnover < 0.0).any():
        raise ValueError("fills contain negative turnover_usdt")
    expected = np.abs(delta_units * multiplier * fill_price)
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
    ts_ser = frame[ts_col]
    if (
        not pd.api.types.is_integer_dtype(ts_ser)
        or pd.api.types.is_bool_dtype(ts_ser)
        or ts_ser.isna().any()
    ):
        raise ValueError(f"{ts_col} must have integer epoch-ms dtype without nulls")
    ts = ts_ser.to_numpy(dtype="int64")
    if not np.all(ts >= MIN_EPOCH_MS):
        raise ValueError(
            f"{ts_col} must be UTC epoch milliseconds (>= {MIN_EPOCH_MS}), got min={int(np.min(ts))}"
        )
    if len(np.unique(ts)) != len(ts):
        raise ValueError(f"duplicate timestamps in {ts_col!r}")
    days = pd.to_datetime(ts - 1, unit="ms", utc=True).floor("D")
    if bar_pct_col is not None:
        if bar_pct_col not in frame.columns:
            raise ValueError(f"missing return column {bar_pct_col!r}")
        pct_vals = frame[bar_pct_col].to_numpy(dtype="float64")
        if not np.isfinite(pct_vals).all():
            raise ValueError(f"non-finite values in {bar_pct_col!r}")
        daily = pd.Series(pct_vals, index=frame.index).groupby(days).sum(min_count=1).sort_index()
    else:
        if price_col not in frame.columns:
            raise ValueError(f"missing price column {price_col!r}")
        px_vals = frame[price_col].to_numpy(dtype="float64")
        if not (np.isfinite(px_vals).all() and (px_vals > 0.0).all()):
            raise ValueError(f"non-finite or non-positive values in {price_col!r}")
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


def _compare_matched_context_field(
    field: str,
    pf_val: Any,
    un_val: Any,
) -> None:
    if field in ("capital", "cost_bps", "fee_bps", "fund_mult"):
        v1 = _require_finite_float(pf_val, f"portfolio_metrics.{field}", minimum=0.0)
        v2 = _require_finite_float(un_val, f"matched_unnetted_metrics.{field}", minimum=0.0)
        if v1 != v2:
            raise ValueError(
                f"matched_unnetted_metrics {field} mismatch: portfolio={pf_val!r} unnetted={un_val!r}"
            )
    elif field == "capped":
        v1 = _require_exact_bool(pf_val, f"portfolio_metrics.{field}")
        v2 = _require_exact_bool(un_val, f"matched_unnetted_metrics.{field}")
        if v1 is not v2:
            raise ValueError(
                f"matched_unnetted_metrics {field} mismatch: portfolio={pf_val!r} unnetted={un_val!r}"
            )
    elif field == "lag_minutes":
        v1 = _require_exact_int(pf_val, f"portfolio_metrics.{field}", minimum=0)
        v2 = _require_exact_int(un_val, f"matched_unnetted_metrics.{field}", minimum=0)
        if v1 != v2:
            raise ValueError(
                f"matched_unnetted_metrics {field} mismatch: portfolio={pf_val!r} unnetted={un_val!r}"
            )
    elif field == "symbols":
        if isinstance(pf_val, (str, bytes)) or isinstance(un_val, (str, bytes)) or not isinstance(
            pf_val, Sequence
        ) or not isinstance(un_val, Sequence):
            raise ValueError(
                f"matched_unnetted_metrics {field} must be sequences: portfolio={pf_val!r} unnetted={un_val!r}"
            )
        if tuple(pf_val) != tuple(un_val):
            raise ValueError(
                f"matched_unnetted_metrics {field} mismatch: portfolio={pf_val!r} unnetted={un_val!r}"
            )
    elif type(pf_val) is not type(un_val) or pf_val != un_val:
        raise ValueError(
            f"matched_unnetted_metrics {field} mismatch: portfolio={pf_val!r} unnetted={un_val!r}"
        )


def compare_fees_and_netting(
    portfolio_metrics: Mapping[str, Any],
    standalone_sleeves: Sequence[Mapping[str, Any]],
    *,
    matched_unnetted_metrics: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Separate standalone-sum fee comparisons from matched-size unnetted netting savings."""
    pf_fills = _require_exact_int(portfolio_metrics["n_fills"], "portfolio_metrics.n_fills", minimum=0)
    pf_fees = _require_finite_float(
        portfolio_metrics["fees_usdt"], "portfolio_metrics.fees_usdt", minimum=0.0
    )
    sum_fills = sum(
        _require_exact_int(s["n_fills"], f"standalone_sleeves[{idx}].n_fills", minimum=0)
        for idx, s in enumerate(standalone_sleeves)
    )
    sum_fees = sum(
        _require_finite_float(s["fees_usdt"], f"standalone_sleeves[{idx}].fees_usdt", minimum=0.0)
        for idx, s in enumerate(standalone_sleeves)
    )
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
        un_fills = _require_exact_int(
            matched_unnetted_metrics["n_fills"], "matched_unnetted_metrics.n_fills", minimum=0
        )
        un_fees = _require_finite_float(
            matched_unnetted_metrics["fees_usdt"], "matched_unnetted_metrics.fees_usdt", minimum=0.0
        )
        for req_field in _MATCHED_NETTING_REQUIRED_FIELDS:
            if (
                req_field not in portfolio_metrics
                or req_field not in matched_unnetted_metrics
                or portfolio_metrics[req_field] is None
                or matched_unnetted_metrics[req_field] is None
            ):
                raise ValueError(
                    f"matched_unnetted_metrics requires non-null {req_field!r} on both sides"
                )
        for field in _MATCHED_NETTING_CONTEXT_FIELDS:
            in_pf = field in portfolio_metrics and portfolio_metrics[field] is not None
            in_un = field in matched_unnetted_metrics and matched_unnetted_metrics[field] is not None
            if in_pf != in_un:
                raise ValueError(
                    f"matched_unnetted_metrics {field} binding missing on one side"
                )
            if in_pf:
                _compare_matched_context_field(
                    field, portfolio_metrics[field], matched_unnetted_metrics[field]
                )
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
    lim = (
        _require_finite_float(exposure_limit, "exposure_limit", minimum=0.0)
        if exposure_limit is not None
        else None
    )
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
        total_rejections += _require_exact_int(m.get("n_rejections", 0), f"{jid}.n_rejections", minimum=0)
        total_violations += _require_exact_int(m.get("n_violations", 0), f"{jid}.n_violations", minimum=0)
        total_breach_bars += _require_exact_int(m.get("n_breach_bars", 0), f"{jid}.n_breach_bars", minimum=0)

        v_codes = job.get("violation_codes")
        if isinstance(v_codes, Mapping):
            for code, count in v_codes.items():
                guard_triggers[str(code)] += _require_exact_int(count, f"{jid}.violation_codes[{code}]", minimum=0)
            nonzero = {str(k) for k, v in v_codes.items() if int(v) > 0}
            if nonzero == {"MISSING_HELD_EXTREMA"}:
                missing_marks_only_jobs.append(jid)
        elif isinstance(m.get("violation_codes"), Mapping):
            for code, count in m["violation_codes"].items():
                guard_triggers[str(code)] += _require_exact_int(count, f"{jid}.violation_codes[{code}]", minimum=0)
            nonzero = {str(k) for k, v in m["violation_codes"].items() if int(v) > 0}
            if nonzero == {"MISSING_HELD_EXTREMA"}:
                missing_marks_only_jobs.append(jid)

        exp_val = m.get("peak_exposure")
        exp_ts = m.get("peak_exposure_ms")
        fv_exp: float | None = None
        if exp_val is not None:
            fv_exp = _require_finite_float(exp_val, f"{jid}.peak_exposure", minimum=0.0)
            if peak_exposure is None or fv_exp > peak_exposure["value"]:
                peak_exposure = {"value": fv_exp, "job_id": jid, "timestamp_ms": exp_ts}

        fb = m.get("first_breach")
        if isinstance(fb, Mapping) and fb.get("timestamp_ms") is not None and fb.get("value") is not None:
            cand_first = {
                "value": _require_finite_float(fb["value"], f"{jid}.first_breach.value", minimum=0.0),
                "job_id": jid,
                "timestamp_ms": _require_exact_int(fb["timestamp_ms"], f"{jid}.first_breach.timestamp_ms"),
            }
            if first_breach is None or cand_first["timestamp_ms"] < first_breach["timestamp_ms"]:
                first_breach = cand_first
        elif lim is not None and fv_exp is not None and fv_exp > lim and exp_ts is not None:
            cand_first = {
                "value": fv_exp,
                "job_id": jid,
                "timestamp_ms": _require_exact_int(exp_ts, f"{jid}.peak_exposure_ms"),
            }
            if first_breach is None or cand_first["timestamp_ms"] < first_breach["timestamp_ms"]:
                first_breach = cand_first

        if lim is not None and fv_exp is not None and fv_exp > lim:
            cand_max = {"value": fv_exp, "job_id": jid, "timestamp_ms": exp_ts}
            if max_breach is None or cand_max["value"] > max_breach["value"]:
                max_breach = cand_max
        mb = m.get("max_breach")
        if isinstance(mb, Mapping) and mb.get("value") is not None:
            cand_max = {
                "value": _require_finite_float(mb["value"], f"{jid}.max_breach.value", minimum=0.0),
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
