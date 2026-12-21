"""Build cached 24-symbol causal PIT Discovery 1h breadth & dispersion panel."""

from __future__ import annotations

import datetime as dt
import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.dev_loader import DISCOVERY_END_MS, load_dev_dataset
from quant_research.step4.universe import DEV_24_SYMBOLS, build_pit_tradable_mask

HOUR_MS = 3_600_000
EXTREME_POS_FUNDING_TH = 0.0003  # +3 bp per settlement (~33% ann at 8h)
EXTREME_NEG_FUNDING_TH = -0.0001  # -1 bp per settlement
DEFAULT_OUT_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-COMMON")
DEFAULT_PARQUET_NAME = "breadth_24sym_discovery_1h.parquet"
DEFAULT_SUMMARY_NAME = "breadth_24sym_discovery_1h_summary.json"


def _resample_5m_to_1h(df: pd.DataFrame) -> pd.DataFrame:
    """Aggregate 5m klines into causal 1h bars keyed by bar-close available_ms."""
    if df.empty:
        return pd.DataFrame(
            columns=["available_ms", "close", "quote_volume", "cvd_quote"]
        )
    work = df.copy()
    work["hour_open_ms"] = (work["open_ms"].astype("int64") // HOUR_MS) * HOUR_MS
    work["hour_avail_ms"] = work["hour_open_ms"] + HOUR_MS
    # Only include rows strictly available by the hourly bar close.
    work = work.loc[work["available_ms"] <= work["hour_avail_ms"]]
    work = work.sort_values("open_ms", kind="mergesort")
    tbq = pd.to_numeric(work["taker_buy_quote_volume"], errors="coerce").fillna(0.0)
    tsq = pd.to_numeric(work["taker_sell_quote_volume"], errors="coerce").fillna(0.0)
    work["cvd_quote"] = tbq - tsq
    work["quote_volume_num"] = pd.to_numeric(work["quote_volume"], errors="coerce").fillna(0.0)
    agg_spec: dict[str, tuple[str, str]] = {
        "quote_volume": ("quote_volume_num", "sum"),
        "cvd_quote": ("cvd_quote", "sum"),
        "n_sub": ("open_ms", "count"),
    }
    if "close" in work.columns:
        work["close_num"] = pd.to_numeric(work["close"], errors="coerce")
        agg_spec["close"] = ("close_num", "last")
    agg = (
        work.groupby("hour_avail_ms", sort=True, as_index=False)
        .agg(**agg_spec)
        .rename(columns={"hour_avail_ms": "available_ms"})
    )
    return agg.loc[agg["available_ms"] <= DISCOVERY_END_MS].reset_index(drop=True)


def _compute_symbol_1h_features(
    symbol: str,
    grid_ms: np.ndarray,
    *,
    tier: str = "discovery",
) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    perp = load_dev_dataset(
        symbol,
        "klines",
        market_type="perp",
        frame="5m",
        tier=tier,  # type: ignore[arg-type]
        columns=["open_ms", "high", "low", "close", "volume", "quote_volume", "taker_buy_quote_volume", "taker_sell_quote_volume"],
    )
    spot = load_dev_dataset(
        symbol,
        "klines",
        market_type="spot",
        frame="5m",
        tier=tier,  # type: ignore[arg-type]
        columns=["open_ms", "volume", "quote_volume", "taker_buy_quote_volume", "taker_sell_quote_volume"],
    )
    oi = load_dev_dataset(
        symbol,
        "oi_metrics",
        market_type="perp",
        frame="5m",
        tier=tier,  # type: ignore[arg-type]
        columns=["create_time_ms", "sum_open_interest"],
    )
    fund = load_dev_dataset(
        symbol,
        "funding",
        market_type="perp",
        frame="settlement",
        tier=tier,  # type: ignore[arg-type]
        columns=["funding_time_ms", "funding_rate", "interval_hours"],
    )

    grid_s = pd.Series(grid_ms, dtype="int64")
    mask_df = build_pit_tradable_mask(
        perp,
        oi_df=oi,
        spot_df=spot,
        eval_ms=grid_s,
    )
    tradable = mask_df["tradable"].to_numpy(dtype=bool)
    reason_counts = mask_df["reason"].value_counts().to_dict()

    n = len(grid_ms)
    grid_df = pd.DataFrame({"available_ms": grid_ms})

    perp_1h = _resample_5m_to_1h(perp)
    spot_1h = _resample_5m_to_1h(spot)

    p_al = grid_df.merge(
        perp_1h[["available_ms", "close", "quote_volume", "cvd_quote"]],
        on="available_ms",
        how="left",
    )
    s_al = grid_df.merge(
        spot_1h[["available_ms", "quote_volume", "cvd_quote"]],
        on="available_ms",
        how="left",
    )

    # Mask closes/flows only when tradable for clean cross-sectional stats, while keeping
    # trailing returns strictly computed from valid observed prices prior to t.
    p_close = pd.to_numeric(p_al["close"], errors="coerce")
    ret_4h = (p_close / p_close.shift(4) - 1.0).to_numpy(dtype="float64")
    ret_24h = (p_close / p_close.shift(24) - 1.0).to_numpy(dtype="float64")
    ret_72h = (p_close / p_close.shift(72) - 1.0).to_numpy(dtype="float64")

    p_qv24 = p_al["quote_volume"].rolling(24, min_periods=12).sum()
    p_cvd24 = p_al["cvd_quote"].rolling(24, min_periods=12).sum()
    s_qv24 = s_al["quote_volume"].rolling(24, min_periods=12).sum()
    s_cvd24 = s_al["cvd_quote"].rolling(24, min_periods=12).sum()
    p_cvd_norm = np.where(p_qv24 > 0.0, p_cvd24 / p_qv24, np.nan)
    s_cvd_norm = np.where(s_qv24 > 0.0, s_cvd24 / s_qv24, np.nan)
    perp_spot_cvd_diff_24h = p_cvd_norm - s_cvd_norm

    # Funding causal as-of alignment (tolerance 24h so inactive tails stay NaN).
    if not fund.empty:
        f_sorted = (
            fund[["available_ms", "funding_rate"]]
            .assign(
                available_ms=lambda d: d["available_ms"].astype("int64"),
                fund_avail_ms=lambda d: d["available_ms"].astype("int64"),
            )
            .sort_values("available_ms", kind="mergesort")
            .drop_duplicates("available_ms", keep="last")
        )
        f_al = pd.merge_asof(
            grid_df, f_sorted, on="available_ms", direction="backward", tolerance=24 * HOUR_MS
        )
        f_valid = f_al["fund_avail_ms"].notna()
        assert (
            f_al.loc[f_valid, "fund_avail_ms"].to_numpy(dtype="int64") <= grid_ms[f_valid]
        ).all(), f"Funding leak for {symbol}"
        fund_rate = pd.to_numeric(f_al["funding_rate"], errors="coerce").to_numpy(dtype="float64")
    else:
        fund_rate = np.full(n, np.nan, dtype="float64")

    # OI causal as-of alignment (uses dev_loader's +5m conservative available_ms).
    if not oi.empty:
        oi_sorted = (
            oi[["available_ms", "sum_open_interest"]]
            .assign(
                available_ms=lambda d: d["available_ms"].astype("int64"),
                oi_avail_ms=lambda d: d["available_ms"].astype("int64"),
                sum_open_interest=lambda d: pd.to_numeric(d["sum_open_interest"], errors="coerce"),
            )
            .dropna(subset=["sum_open_interest"])
            .sort_values("available_ms", kind="mergesort")
            .drop_duplicates("available_ms", keep="last")
        )
        oi_al = pd.merge_asof(
            grid_df, oi_sorted, on="available_ms", direction="backward", tolerance=HOUR_MS
        )
        oi_valid = oi_al["oi_avail_ms"].notna()
        assert (
            oi_al.loc[oi_valid, "oi_avail_ms"].to_numpy(dtype="int64") <= grid_ms[oi_valid]
        ).all(), f"OI leak for {symbol}"
        oi_s = pd.to_numeric(oi_al["sum_open_interest"], errors="coerce")
        oi_chg_24h = (oi_s / oi_s.shift(24) - 1.0).to_numpy(dtype="float64")
        oi_chg_24h = np.where(np.isfinite(oi_chg_24h), oi_chg_24h, np.nan)
    else:
        oi_chg_24h = np.full(n, np.nan, dtype="float64")

    # Apply PIT tradable mask so pre-listing and dead/frozen tails (e.g. MATIC/FTM) are excluded.
    ret_4h = np.where(tradable, ret_4h, np.nan)
    ret_24h = np.where(tradable, ret_24h, np.nan)
    ret_72h = np.where(tradable, ret_72h, np.nan)
    fund_rate = np.where(tradable, fund_rate, np.nan)
    oi_chg_24h = np.where(tradable, oi_chg_24h, np.nan)
    perp_spot_cvd_diff_24h = np.where(tradable, perp_spot_cvd_diff_24h, np.nan)

    active_idx = np.flatnonzero(tradable)
    first_active = (
        dt.datetime.fromtimestamp(grid_ms[active_idx[0]] / 1000.0, tz=dt.UTC).isoformat()
        if len(active_idx)
        else None
    )
    last_active = (
        dt.datetime.fromtimestamp(grid_ms[active_idx[-1]] / 1000.0, tz=dt.UTC).isoformat()
        if len(active_idx)
        else None
    )
    stats = {
        "symbol": symbol,
        "tradable_hours": int(tradable.sum()),
        "total_hours": int(n),
        "first_tradable_utc": first_active,
        "last_tradable_utc": last_active,
        "reason_counts": {str(k): int(v) for k, v in reason_counts.items()},
    }
    feats = {
        "tradable": tradable,
        "ret_4h": ret_4h,
        "ret_24h": ret_24h,
        "ret_72h": ret_72h,
        "funding_rate": fund_rate,
        "oi_chg_24h": oi_chg_24h,
        "perp_spot_cvd_diff_24h": perp_spot_cvd_diff_24h,
    }
    return feats, stats


def _safe_nanmedian(mat: np.ndarray) -> np.ndarray:
    valid = np.isfinite(mat).any(axis=1)
    out = np.full(mat.shape[0], np.nan, dtype="float64")
    if valid.any():
        out[valid] = np.nanmedian(mat[valid], axis=1)
    return out


def _safe_nanstd(mat: np.ndarray) -> np.ndarray:
    cnt = np.isfinite(mat).sum(axis=1)
    out = np.full(mat.shape[0], np.nan, dtype="float64")
    ok = cnt >= 2
    if ok.any():
        out[ok] = np.nanstd(mat[ok], axis=1, ddof=1)
    return out


def _safe_pct_cond(mat: np.ndarray, cond_fn) -> np.ndarray:
    finite = np.isfinite(mat)
    denom = finite.sum(axis=1)
    num = (finite & cond_fn(mat)).sum(axis=1)
    out = np.full(mat.shape[0], np.nan, dtype="float64")
    ok = denom > 0
    out[ok] = num[ok] / denom[ok]
    return out


def build_breadth_cache(
    out_dir: Path = DEFAULT_OUT_DIR,
    *,
    symbols: tuple[str, ...] = DEV_24_SYMBOLS,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    t0 = time.monotonic()
    with tier1_light_slot(requested_workers=2, timeout_s=300.0), pinned_thread_env(1):
        # Determine earliest hourly close strictly inside Discovery using BTCUSDT.
        btc_probe = load_dev_dataset(
            "BTCUSDT", "klines", market_type="perp", frame="5m", tier="discovery", columns=["open_ms"]
        )
        first_open_ms = int(btc_probe["open_ms"].min())
        start_avail_ms = ((first_open_ms // HOUR_MS) + 1) * HOUR_MS
        grid_ms = np.arange(start_avail_ms, DISCOVERY_END_MS + 1, HOUR_MS, dtype="int64")
        assert int(grid_ms[-1]) <= DISCOVERY_END_MS
        n_rows = len(grid_ms)
        n_syms = len(symbols)

        tradable_mat = np.zeros((n_rows, n_syms), dtype=bool)
        ret_4h_mat = np.full((n_rows, n_syms), np.nan, dtype="float64")
        ret_24h_mat = np.full((n_rows, n_syms), np.nan, dtype="float64")
        ret_72h_mat = np.full((n_rows, n_syms), np.nan, dtype="float64")
        fund_mat = np.full((n_rows, n_syms), np.nan, dtype="float64")
        oi_chg_mat = np.full((n_rows, n_syms), np.nan, dtype="float64")
        cvd_diff_mat = np.full((n_rows, n_syms), np.nan, dtype="float64")

        per_symbol_stats: list[dict[str, Any]] = []
        for idx, sym in enumerate(symbols):
            feats, stats = _compute_symbol_1h_features(sym, grid_ms, tier="discovery")
            tradable_mat[:, idx] = feats["tradable"]
            ret_4h_mat[:, idx] = feats["ret_4h"]
            ret_24h_mat[:, idx] = feats["ret_24h"]
            ret_72h_mat[:, idx] = feats["ret_72h"]
            fund_mat[:, idx] = feats["funding_rate"]
            oi_chg_mat[:, idx] = feats["oi_chg_24h"]
            cvd_diff_mat[:, idx] = feats["perp_spot_cvd_diff_24h"]
            per_symbol_stats.append(stats)

    panel = pd.DataFrame(
        {
            "open_ms": grid_ms - HOUR_MS,
            "available_ms": grid_ms,
            "n_tradable": tradable_mat.sum(axis=1).astype("int32"),
            "pct_pos_ret_4h": _safe_pct_cond(ret_4h_mat, lambda x: x > 0.0),
            "pct_pos_ret_24h": _safe_pct_cond(ret_24h_mat, lambda x: x > 0.0),
            "pct_pos_ret_72h": _safe_pct_cond(ret_72h_mat, lambda x: x > 0.0),
            "median_ret_24h": _safe_nanmedian(ret_24h_mat),
            "ret_dispersion_24h": _safe_nanstd(ret_24h_mat),
            "median_funding_rate": _safe_nanmedian(fund_mat),
            "funding_dispersion": _safe_nanstd(fund_mat),
            "pct_extreme_pos_funding": _safe_pct_cond(
                fund_mat, lambda x: x >= EXTREME_POS_FUNDING_TH
            ),
            "pct_extreme_neg_funding": _safe_pct_cond(
                fund_mat, lambda x: x <= EXTREME_NEG_FUNDING_TH
            ),
            "median_oi_chg_24h": _safe_nanmedian(oi_chg_mat),
            "pct_oi_expanding_24h": _safe_pct_cond(oi_chg_mat, lambda x: x > 0.0),
            "median_perp_spot_cvd_diff_24h": _safe_nanmedian(cvd_diff_mat),
        }
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    parquet_path = out_dir / DEFAULT_PARQUET_NAME
    summary_path = out_dir / DEFAULT_SUMMARY_NAME
    panel.to_parquet(parquet_path, index=False)

    feature_cols = [c for c in panel.columns if c not in ("open_ms", "available_ms")]
    col_stats: dict[str, dict[str, float | int | None]] = {}
    for c in feature_cols:
        s = pd.to_numeric(panel[c], errors="coerce")
        finite = s[np.isfinite(s)]
        col_stats[c] = {
            "non_null": len(finite),
            "null_count": len(s) - len(finite),
            "mean": float(finite.mean()) if len(finite) else None,
            "std": float(finite.std()) if len(finite) > 1 else None,
            "min": float(finite.min()) if len(finite) else None,
            "p50": float(finite.median()) if len(finite) else None,
            "max": float(finite.max()) if len(finite) else None,
        }

    summary = {
        "schema_version": "1.0",
        "generated_utc": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tier": "discovery",
        "discovery_end_ms": int(DISCOVERY_END_MS),
        "parquet_path": str(parquet_path),
        "row_count": len(panel),
        "min_open_ms": int(panel["open_ms"].min()),
        "max_available_ms": int(panel["available_ms"].max()),
        "min_available_utc": dt.datetime.fromtimestamp(
            int(panel["available_ms"].min()) / 1000.0, tz=dt.UTC
        ).isoformat(),
        "max_available_utc": dt.datetime.fromtimestamp(
            int(panel["available_ms"].max()) / 1000.0, tz=dt.UTC
        ).isoformat(),
        "symbols_count": int(n_syms),
        "symbols": list(symbols),
        "thresholds": {
            "extreme_pos_funding_rate": EXTREME_POS_FUNDING_TH,
            "extreme_neg_funding_rate": EXTREME_NEG_FUNDING_TH,
            "oi_availability_note": "create_time_ms + 300_000 ms (conservative assumption)",
        },
        "elapsed_s": round(time.monotonic() - t0, 2),
        "column_stats": col_stats,
        "per_symbol_tradability": per_symbol_stats,
    }
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return panel, summary


def main() -> int:
    _panel, summary = build_breadth_cache()
    print(
        f"Wrote {summary['parquet_path']} ({summary['row_count']} rows, "
        f"elapsed={summary['elapsed_s']}s, max_avail={summary['max_available_utc']})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
