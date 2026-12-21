"""Causal discovery-tier data panel builder for W2-PA1-TREND-PULLBACK.

Hard physics enforced:
- Exclusively loads tier='discovery' (2021-12 warmup, 2022-01..2024-12 eval) via dev_loader.
- Compute wrapped in compute_gate.tier1_light_slot(requested_workers=2, timeout_s=360.0)
  + pinned_thread_env(1).
- Strict as-of causal alignment (feature.available_ms <= decision_ms) verified via eval_harness.
- Funding ledger built directly via eval_harness.build_funding_ledger (mark_klines join,
  handles SOL 2h/4h/8h cadence).
- Raw OI <= 0.0 glitches masked to NaN before any downstream math.
- Delayed spot bars (e.g. 1 delayed SOL spot 5m bar avail=close+476ms) masked when
  spot_available_ms > decision_ms.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.dev_loader import (
    DISCOVERY_END_MS,
    load_dev_dataset,
    load_funding,
    load_open_interest,
)
from quant_research.step4.lanes.common.eval_harness import (
    DAY_MS,
    HOUR_MS,
    assert_causal_alignment,
    build_funding_ledger,
    causal_asof_join,
)
from quant_research.step4.lanes.w2_pa1_pullback import EVAL_START_MS, SYMBOLS

BREADTH_PARQUET = Path(
    "/root/workspace/quant/evidence/PKG-STEP4-COMMON/breadth_24sym_discovery_1h.parquet"
)
EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W2-PA1-PULLBACK")
CACHE_DIR = EVIDENCE_DIR / "cache"

KLINE_COLS: tuple[str, ...] = (
    "open_ms",
    "close_ms",
    "available_ms",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "quote_volume",
    "taker_buy_volume",
    "taker_buy_quote_volume",
    "taker_sell_volume",
    "taker_sell_quote_volume",
)
MARK_COLS: tuple[str, ...] = ("open_ms", "close_ms", "available_ms", "open", "high", "low", "close")
FUNDING_COLS: tuple[str, ...] = (
    "funding_time_ms",
    "available_ms",
    "funding_rate",
    "interval_hours",
)
OI_COLS: tuple[str, ...] = (
    "create_time_ms",
    "available_ms",
    "sum_open_interest",
    "sum_open_interest_value",
    "count_toptrader_long_short_ratio",
    "sum_toptrader_long_short_ratio",
    "count_long_short_ratio",
    "sum_taker_long_short_vol_ratio",
)
BREADTH_COLS: tuple[str, ...] = (
    "available_ms",
    "n_tradable",
    "pct_pos_ret_4h",
    "pct_pos_ret_24h",
    "pct_pos_ret_72h",
    "median_ret_24h",
    "ret_dispersion_24h",
    "median_funding_rate",
    "funding_dispersion",
    "pct_extreme_pos_funding",
    "pct_extreme_neg_funding",
    "median_oi_chg_24h",
    "pct_oi_expanding_24h",
    "median_perp_spot_cvd_diff_24h",
)


def _aggregate_klines_causal(df_5m: pd.DataFrame, bar_hours: int) -> pd.DataFrame:
    """Aggregate 5m klines onto fixed UTC bar_hours grid preserving max constituent available_ms."""
    bar_ms = int(bar_hours) * HOUR_MS
    expected_5m = int(bar_hours) * 12
    df = df_5m.sort_values("open_ms", kind="mergesort").drop_duplicates("open_ms", keep="last")
    bar_open = (df["open_ms"].to_numpy(dtype="int64") // bar_ms) * bar_ms
    work = df.assign(bar_open_ms=bar_open)

    agg = (
        work.groupby("bar_open_ms", sort=True)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
            quote_volume=("quote_volume", "sum"),
            taker_buy_volume=("taker_buy_volume", "sum"),
            taker_buy_quote_volume=("taker_buy_quote_volume", "sum"),
            taker_sell_volume=("taker_sell_volume", "sum"),
            taker_sell_quote_volume=("taker_sell_quote_volume", "sum"),
            max_avail_ms=("available_ms", "max"),
            n_5m=("open_ms", "count"),
        )
        .reset_index()
        .rename(columns={"bar_open_ms": "open_ms"})
    )
    agg["close_ms"] = agg["open_ms"] + bar_ms
    agg["available_ms"] = np.maximum(
        agg["close_ms"].to_numpy(dtype="int64"),
        agg["max_avail_ms"].to_numpy(dtype="int64"),
    )
    agg["complete_bar"] = agg["n_5m"] == expected_5m
    agg = agg.loc[agg["available_ms"] <= DISCOVERY_END_MS].reset_index(drop=True)
    return agg.drop(columns=["max_avail_ms"])


def _clean_oi_frame(oi_raw: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    """Sanitize raw 5m OI glitches (<= 0.0 -> NaN) while preserving causal available_ms."""
    oi = (
        oi_raw.sort_values("available_ms", kind="mergesort")
        .drop_duplicates("available_ms", keep="last")
        .reset_index(drop=True)
    )
    glitches: dict[str, int] = {}
    pos_cols = (
        "sum_open_interest",
        "sum_open_interest_value",
        "count_toptrader_long_short_ratio",
        "sum_toptrader_long_short_ratio",
        "count_long_short_ratio",
        "sum_taker_long_short_vol_ratio",
    )
    for col in pos_cols:
        if col in oi.columns:
            vals = pd.to_numeric(oi[col], errors="coerce")
            bad = vals.notna() & (vals <= 0.0)
            glitches[col] = int(bad.sum())
            oi[col] = vals.where(~bad, np.nan)
    return oi, glitches


def _compute_causal_unit_risk(
    close: np.ndarray,
    open_ms: np.ndarray,
    *,
    bar_hours: int,
    vol_lookback_hours: int = 168,
    vol_floor_pct: float = 0.002,
) -> np.ndarray:
    """Causal trailing daily vol for entry bar i using strictly closes <= i-1."""
    n = len(close)
    out = np.full(n, float(vol_floor_pct), dtype="float64")
    if n < 3:
        return out
    lookback_bars = max(2, round(vol_lookback_hours / bar_hours))
    bars_per_day = float(DAY_MS / (bar_hours * HOUR_MS))
    log_ret = pd.Series(np.log(np.maximum(close, 1e-12))).diff()
    roll_std = log_ret.rolling(
        lookback_bars, min_periods=max(2, min(12, lookback_bars))
    ).std()
    daily_vol = (roll_std.shift(1) * np.sqrt(bars_per_day)).to_numpy(dtype="float64")
    finite = np.isfinite(daily_vol)
    out[finite] = np.maximum(daily_vol[finite], float(vol_floor_pct))
    return out


def load_breadth_1h() -> pd.DataFrame:
    """Load precomputed 24-symbol PIT breadth (discovery tier only) and verify boundary."""
    if not BREADTH_PARQUET.is_file():
        raise FileNotFoundError(f"Missing PIT breadth parquet: {BREADTH_PARQUET}")
    df = pd.read_parquet(BREADTH_PARQUET)
    max_av = int(df["available_ms"].max())
    if max_av > DISCOVERY_END_MS:
        raise PermissionError(
            f"Breadth parquet crosses discovery wall: max_available_ms={max_av} > {DISCOVERY_END_MS}"
        )
    cols = [c for c in BREADTH_COLS if c in df.columns]
    return (
        df[cols]
        .sort_values("available_ms", kind="mergesort")
        .drop_duplicates("available_ms", keep="last")
        .reset_index(drop=True)
    )


def load_symbol_panel(
    symbol: str,
    bar_hours: Literal[1, 4] = 1,
    *,
    use_cache: bool = True,
    cache_dir: Path = CACHE_DIR,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    """Build or load cached causal discovery panel + funding ledger for one symbol."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    panel_path = cache_dir / f"{symbol}_{bar_hours}h_panel.parquet"
    fund_path = cache_dir / f"{symbol}_funding_ledger.parquet"
    audit_path = cache_dir / f"{symbol}_{bar_hours}h_audit.json"

    if use_cache and panel_path.is_file() and fund_path.is_file() and audit_path.is_file():
        return (
            pd.read_parquet(panel_path),
            pd.read_parquet(fund_path),
            json.loads(audit_path.read_text(encoding="utf-8")),
        )

    with tier1_light_slot(requested_workers=2, timeout_s=360.0), pinned_thread_env(1):
        perp_5m = load_dev_dataset(
            symbol,
            "klines",
            market_type="perp",
            frame="5m",
            tier="discovery",
            columns=KLINE_COLS,
        )
        spot_5m = load_dev_dataset(
            symbol,
            "klines",
            market_type="spot",
            frame="5m",
            tier="discovery",
            columns=KLINE_COLS,
        )
        mark_5m = load_dev_dataset(
            symbol,
            "mark_klines",
            market_type="perp",
            frame="5m",
            tier="discovery",
            columns=MARK_COLS,
        )
        fund_raw = load_funding(symbol, tier="discovery", columns=FUNDING_COLS)
        oi_raw = load_open_interest(symbol, tier="discovery", columns=OI_COLS)
        breadth_1h = load_breadth_1h()

        perp_bar = _aggregate_klines_causal(perp_5m, bar_hours)
        spot_bar = _aggregate_klines_causal(spot_5m, bar_hours)
        oi_clean, oi_glitches = _clean_oi_frame(oi_raw)
        funding_ledger = build_funding_ledger(fund_raw, mark_5m)

    # Decision timestamp is strictly the bar's causal availability (close_ms, or later if delayed)
    panel = perp_bar.copy()
    panel["decision_ms"] = panel["available_ms"].astype("int64")

    # 1) Spot kline join: exact open_ms match, mask any delayed spot bar with spot_available_ms > decision_ms
    spot_ren = spot_bar.rename(
        columns={c: f"spot_{c}" for c in spot_bar.columns if c != "open_ms"}
    )
    panel = panel.merge(spot_ren, on="open_ms", how="left")
    delayed_spot_mask = panel["spot_available_ms"].notna() & (
        panel["spot_available_ms"] > panel["decision_ms"]
    )
    n_spot_delayed = int(delayed_spot_mask.sum())
    if n_spot_delayed > 0:
        spot_cols = [c for c in panel.columns if c.startswith("spot_")]
        panel.loc[delayed_spot_mask, spot_cols] = np.nan
    assert_causal_alignment(
        panel["spot_available_ms"],
        panel["decision_ms"],
        label=f"{symbol}_spot_{bar_hours}h",
        allow_null_feature=True,
    )

    # 2) OI / LSR join via eval_harness.causal_asof_join (available_ms <= decision_ms, 2h tolerance)
    oi_feat_cols = [
        "sum_open_interest",
        "sum_open_interest_value",
        "count_toptrader_long_short_ratio",
        "sum_toptrader_long_short_ratio",
        "count_long_short_ratio",
        "sum_taker_long_short_vol_ratio",
    ]
    panel = causal_asof_join(
        panel,
        oi_clean[["available_ms", *oi_feat_cols]],
        decision_col="decision_ms",
        feature_avail_col="available_ms",
        feature_cols=oi_feat_cols,
        tolerance_ms=2 * HOUR_MS,
        feature_avail_out_col="oi_available_ms",
        suffix="_oi",
        label=f"{symbol}_oi_{bar_hours}h",
        allow_null_feature=True,
    )
    if "available_ms_oi" in panel.columns:
        panel = panel.drop(columns=["available_ms_oi"])

    # 3) 24-sym PIT breadth join via eval_harness.causal_asof_join (available_ms <= decision_ms, 2h tolerance)
    b_feat_cols = [c for c in breadth_1h.columns if c != "available_ms"]
    panel = causal_asof_join(
        panel,
        breadth_1h,
        decision_col="decision_ms",
        feature_avail_col="available_ms",
        feature_cols=b_feat_cols,
        tolerance_ms=2 * HOUR_MS,
        feature_avail_out_col="breadth_available_ms",
        suffix="_breadth",
        label=f"{symbol}_breadth_{bar_hours}h",
        allow_null_feature=True,
    )
    if "available_ms_breadth" in panel.columns:
        panel = panel.drop(columns=["available_ms_breadth"])

    # 4) Causal daily unit risk (entry bar i uses closes <= i-1, full warmup from 2021-12)
    panel["unit_risk_pct"] = _compute_causal_unit_risk(
        panel["close"].to_numpy(dtype="float64"),
        panel["open_ms"].to_numpy(dtype="int64"),
        bar_hours=bar_hours,
        vol_lookback_hours=168,
        vol_floor_pct=0.002,
    )

    dt_utc = pd.to_datetime(panel["open_ms"], unit="ms", utc=True)
    panel["year"] = dt_utc.dt.year.astype("int32")
    panel["is_eval"] = panel["open_ms"] >= EVAL_START_MS

    # Enforce discovery ceiling
    assert int(panel["available_ms"].max()) <= DISCOVERY_END_MS

    audit: dict[str, Any] = {
        "symbol": symbol,
        "bar_hours": int(bar_hours),
        "n_bars_total": len(panel),
        "n_bars_eval": int(panel["is_eval"].sum()),
        "start_utc": str(dt_utc.iloc[0]),
        "end_utc": str(dt_utc.iloc[-1]),
        "eval_start_utc": str(
            pd.to_datetime(panel.loc[panel["is_eval"], "open_ms"].iloc[0], unit="ms", utc=True)
        ),
        "complete_perp_pct": round(100.0 * float(panel["complete_bar"].mean()), 3),
        "spot_coverage_pct": round(100.0 * float(panel["spot_close"].notna().mean()), 3),
        "n_spot_delayed_masked": n_spot_delayed,
        "oi_coverage_eval_pct": round(
            100.0 * float(panel.loc[panel["is_eval"], "sum_open_interest"].notna().mean()), 3
        ),
        "lsr_coverage_eval_pct": round(
            100.0 * float(panel.loc[panel["is_eval"], "count_long_short_ratio"].notna().mean()), 3
        ),
        "oi_glitches_masked": oi_glitches,
        "breadth_coverage_eval_pct": round(
            100.0 * float(panel.loc[panel["is_eval"], "pct_pos_ret_24h"].notna().mean()), 3
        ),
        "funding_rows": len(funding_ledger),
        "funding_mark_stale_rows": int(funding_ledger["mark_stale"].sum())
        if not funding_ledger.empty
        else 0,
        "funding_intervals": {
            str(int(k)): int(v)
            for k, v in funding_ledger["interval_hours"].dropna().value_counts().items()
        },
    }

    panel.to_parquet(panel_path, index=False)
    funding_ledger.to_parquet(fund_path, index=False)
    audit_path.write_text(json.dumps(audit, indent=2), encoding="utf-8")
    return panel, funding_ledger, audit


def build_all_panels(*, use_cache: bool = True) -> dict[str, Any]:
    """Build and audit 1h and 4h panels for BTCUSDT, ETHUSDT, SOLUSDT."""
    summary: dict[str, Any] = {}
    for sym in SYMBOLS:
        summary[sym] = {}
        for bh in (1, 4):
            _panel, _fund, audit = load_symbol_panel(sym, bh, use_cache=use_cache)
            summary[sym][f"{bh}h"] = audit
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    (EVIDENCE_DIR / "data_audit.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


if __name__ == "__main__":
    res = build_all_panels(use_cache=False)
    print(json.dumps(res, indent=2))
