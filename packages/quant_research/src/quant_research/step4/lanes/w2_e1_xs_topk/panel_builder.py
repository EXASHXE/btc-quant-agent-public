"""Build and cache a compact causal 4h 24-symbol Discovery panel for W2-E1-XS-TOPK.

Hard Physics & Causality Contract:
- Uses ONLY quant_research.step4.universe.DEV_24_SYMBOLS on tier='discovery'
  (2021-12 warmup, 2022-01..2024-12 eval). NEVER accesses HYPEUSDT, selection,
  internal_audit, or holdout.
- Runs ONCE under tier2_heavy_exclusive(timeout_s=420.0) + pinned_thread_env(1).
- Applies universe.build_pit_tradable_mask(...) to EVERY symbol.
- Filters raw OI <= 0 glitch rows pre-asof; audits 2022-03-07 13h OI drop glitch.
- Handles delayed spot bars (incl. SOL +476ms bar) via strictly causal merge_asof
  on 5m cumulative flow sums + spot close, enforcing spot_available_ms <= decision_ms.
- Joins mark_klines for exact funding ledgers via eval_harness.build_funding_ledger
  (funding.mark_price is 100% null; SOL 2/4/8h cadence preserved).
- Pre-computes OI +60m extra latency columns (clsr_lag60m, oi_lag60m) for zero-reload
  L2 falsification.
"""

from __future__ import annotations

import datetime as dt
import json
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier2_heavy_exclusive
from quant_research.step4.dev_loader import (
    DISCOVERY_END_MS,
    load_dev_dataset,
    load_funding,
    load_open_interest,
)
from quant_research.step4.lanes.common.eval_harness import (
    HOUR_MS,
    assert_causal_alignment,
    build_funding_ledger,
)
from quant_research.step4.universe import DEV_24_SYMBOLS, build_pit_tradable_mask

BAR_HOURS: int = 4
BAR_MS: int = BAR_HOURS * HOUR_MS
EVIDENCE_DIR: Path = Path("/root/workspace/quant/evidence/PKG-STEP4-W2-E1-XS-TOPK")
PANEL_PATH: Path = EVIDENCE_DIR / "panel_24sym_4h.parquet"
FUNDING_PATH: Path = EVIDENCE_DIR / "funding_24sym_discovery.parquet"
AUDIT_PATH: Path = EVIDENCE_DIR / "panel_audit.json"

OI_VALUE_COLS: tuple[str, ...] = (
    "sum_open_interest",
    "sum_open_interest_value",
    "count_long_short_ratio",
    "count_toptrader_long_short_ratio",
    "sum_toptrader_long_short_ratio",
    "sum_taker_long_short_vol_ratio",
)


def _aggregate_perp_4h(perp_5m: pd.DataFrame, grid_open_ms: np.ndarray) -> pd.DataFrame:
    """Aggregate 5m perp klines onto fixed UTC 4h grid with strict causality."""
    grid_df = pd.DataFrame(
        {
            "open_ms": grid_open_ms.astype("int64"),
            "close_ms": (grid_open_ms + BAR_MS).astype("int64"),
            "decision_ms": (grid_open_ms + BAR_MS).astype("int64"),
        }
    )
    if perp_5m.empty:
        return grid_df

    df = perp_5m.sort_values("open_ms", kind="mergesort").drop_duplicates("open_ms", keep="last").copy()
    df["bar_open_ms"] = (df["open_ms"].astype("int64") // BAR_MS) * BAR_MS
    df["bar_close_ms"] = df["bar_open_ms"] + BAR_MS
    # Strictly exclude any 5m sub-bar whose available_ms exceeds the 4h bar close.
    df = df.loc[df["available_ms"] <= df["bar_close_ms"]].copy()

    for col in ("open", "high", "low", "close", "volume", "quote_volume", "trade_count",
                "taker_buy_quote_volume", "taker_sell_quote_volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")

    agg = (
        df.groupby("bar_open_ms", sort=True, as_index=False)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
            quote_volume=("quote_volume", "sum"),
            trade_count=("trade_count", "sum"),
            taker_buy_quote_volume=("taker_buy_quote_volume", "sum"),
            taker_sell_quote_volume=("taker_sell_quote_volume", "sum"),
            perp_n_5m=("open_ms", "count"),
            perp_max_avail_ms=("available_ms", "max"),
        )
        .rename(columns={"bar_open_ms": "open_ms"})
    )
    merged = grid_df.merge(agg, on="open_ms", how="left")
    valid = merged["perp_max_avail_ms"].notna()
    if valid.any():
        assert_causal_alignment(
            merged.loc[valid, "perp_max_avail_ms"],
            merged.loc[valid, "decision_ms"],
            label="perp_4h",
        )
    return merged


def _attach_spot_4h_asof(
    panel: pd.DataFrame, spot_5m: pd.DataFrame, *, symbol: str
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Attach spot close and exact causal 4h spot flows via merge_asof on 5m cumulative sums.

    Handles delayed spot bars (such as SOL's +476ms bar) without future peeking or
    double-counting volume across consecutive 4h bars.
    """
    out = panel.copy()
    if spot_5m.empty:
        for col in ("spot_close", "spot_quote_volume", "spot_net_taker_q", "spot_available_ms"):
            out[col] = np.nan
        return out, {"n_delayed_5m_gt_close": 0, "spot_non_null_bars": 0}

    s = spot_5m.sort_values("available_ms", kind="mergesort").drop_duplicates("open_ms", keep="last").copy()
    s["bar_close_ms"] = ((s["open_ms"].astype("int64") // BAR_MS) + 1) * BAR_MS
    n_delayed = int((s["available_ms"] > s["bar_close_ms"]).sum())

    s["close_num"] = pd.to_numeric(s["close"], errors="coerce")
    s["qv_num"] = pd.to_numeric(s["quote_volume"], errors="coerce").fillna(0.0)
    tbq = pd.to_numeric(s["taker_buy_quote_volume"], errors="coerce").fillna(0.0)
    tsq = pd.to_numeric(s["taker_sell_quote_volume"], errors="coerce").fillna(0.0)
    s["net_q_num"] = tbq - tsq

    # Aggregate any duplicate available_ms cleanly, then take exact running cumulative sums.
    s_agg = (
        s.groupby("available_ms", sort=True, as_index=False)
        .agg(
            spot_close=("close_num", "last"),
            _qv=("qv_num", "sum"),
            _net_q=("net_q_num", "sum"),
            _cnt=("open_ms", "count"),
        )
    )
    s_agg["cum_qv"] = s_agg["_qv"].cumsum()
    s_agg["cum_net_q"] = s_agg["_net_q"].cumsum()
    s_agg["cum_cnt"] = s_agg["_cnt"].cumsum()
    s_agg["spot_available_ms"] = s_agg["available_ms"].astype("int64")

    left = out[["decision_ms"]].sort_values("decision_ms", kind="mergesort").copy()
    m = pd.merge_asof(
        left,
        s_agg[["spot_available_ms", "spot_close", "cum_qv", "cum_net_q", "cum_cnt"]],
        left_on="decision_ms",
        right_on="spot_available_ms",
        direction="backward",
        tolerance=BAR_MS,
    )
    assert_causal_alignment(
        m["spot_available_ms"],
        m["decision_ms"],
        label=f"{symbol}_spot_asof",
        allow_null_feature=True,
    )

    # Difference running cumulative sums across consecutive 4h boundaries -> exact 4h flow.
    valid_spot = m["spot_available_ms"].notna()
    prev_valid = valid_spot.shift(1, fill_value=False)
    # First valid bar uses its cumulative sum since listing; subsequent contiguous bars use diff.
    qv_diff = m["cum_qv"].diff()
    net_diff = m["cum_net_q"].diff()
    cnt_diff = m["cum_cnt"].diff()

    # If a gap > BAR_MS occurred (prev_valid is False), only take flow if cum_cnt is small (<= 48), else NaN.
    spot_qv = np.where(valid_spot & prev_valid, qv_diff, np.where(valid_spot & (m["cum_cnt"] <= 48), m["cum_qv"], np.nan))
    spot_net = np.where(valid_spot & prev_valid, net_diff, np.where(valid_spot & (m["cum_cnt"] <= 48), m["cum_net_q"], np.nan))
    spot_cnt = np.where(valid_spot & prev_valid, cnt_diff, np.where(valid_spot & (m["cum_cnt"] <= 48), m["cum_cnt"], np.nan))

    out["spot_close"] = m["spot_close"].to_numpy(dtype="float64")
    out["spot_quote_volume"] = spot_qv.astype("float64")
    out["spot_net_taker_q"] = spot_net.astype("float64")
    out["spot_n_5m"] = spot_cnt.astype("float64")
    out["spot_available_ms"] = m["spot_available_ms"].to_numpy(dtype="float64")

    return out, {
        "n_delayed_5m_gt_close": n_delayed,
        "spot_non_null_bars": int(valid_spot.sum()),
    }


def _attach_premium_and_funding_4h(
    panel: pd.DataFrame,
    prem_5m: pd.DataFrame,
    funding_ledger: pd.DataFrame,
    *,
    symbol: str,
) -> pd.DataFrame:
    """Attach causal 4h premium/basis and funding rate features."""
    out = panel.copy()

    # 1) Premium klines (perp-index basis)
    if not prem_5m.empty:
        p = prem_5m.sort_values("open_ms", kind="mergesort").drop_duplicates("open_ms", keep="last").copy()
        p["bar_open_ms"] = (p["open_ms"].astype("int64") // BAR_MS) * BAR_MS
        p["bar_close_ms"] = p["bar_open_ms"] + BAR_MS
        p = p.loc[p["available_ms"] <= p["bar_close_ms"]].copy()
        p["close_num"] = pd.to_numeric(p["close"], errors="coerce")
        p_agg = (
            p.groupby("bar_open_ms", sort=True, as_index=False)
            .agg(
                prem_close=("close_num", "last"),
                prem_mean_4h=("close_num", "mean"),
                prem_avail_ms=("available_ms", "max"),
            )
            .rename(columns={"bar_open_ms": "open_ms"})
        )
        out = out.merge(p_agg, on="open_ms", how="left")
        valid_p = out["prem_avail_ms"].notna()
        if valid_p.any():
            assert_causal_alignment(
                out.loc[valid_p, "prem_avail_ms"],
                out.loc[valid_p, "decision_ms"],
                label=f"{symbol}_prem_4h",
            )
    else:
        out["prem_close"] = np.nan
        out["prem_mean_4h"] = np.nan
        out["prem_avail_ms"] = np.nan

    # 2) Funding settlements (causal as-of + exact trailing cumulative funding over 24h / 72h / 168h)
    if not funding_ledger.empty:
        f = funding_ledger.sort_values("funding_time_ms", kind="mergesort").copy()
        f["funding_time_ms"] = f["funding_time_ms"].astype("int64")
        f["funding_rate"] = pd.to_numeric(f["funding_rate"], errors="coerce")
        f["interval_hours"] = pd.to_numeric(f["interval_hours"], errors="coerce").fillna(8.0)
        f["funding_8h_equiv"] = f["funding_rate"] * (8.0 / np.maximum(f["interval_hours"], 1.0))

        # Latest settlement available at decision_ms (tolerance 24h)
        m_f = pd.merge_asof(
            out[["decision_ms"]],
            f[["funding_time_ms", "funding_rate", "interval_hours", "funding_8h_equiv"]].rename(
                columns={"funding_time_ms": "fund_avail_ms"}
            ),
            left_on="decision_ms",
            right_on="fund_avail_ms",
            direction="backward",
            tolerance=24 * HOUR_MS,
        )
        assert_causal_alignment(
            m_f["fund_avail_ms"], out["decision_ms"], label=f"{symbol}_funding_asof"
        )
        out["funding_rate"] = m_f["funding_rate"].to_numpy(dtype="float64")
        out["funding_8h_equiv"] = m_f["funding_8h_equiv"].to_numpy(dtype="float64")
        out["funding_interval_h"] = m_f["interval_hours"].to_numpy(dtype="float64")

        # Exact cumulative funding settled inside (decision_ms - W, decision_ms] via searchsorted
        ft = f["funding_time_ms"].to_numpy(dtype="int64")
        fr = f["funding_rate"].fillna(0.0).to_numpy(dtype="float64")
        cs = np.concatenate(([0.0], np.cumsum(fr)))
        dec = out["decision_ms"].to_numpy(dtype="int64")
        hi_idx = np.searchsorted(ft, dec, side="right")
        for wh in (24, 72, 168):
            lo_idx = np.searchsorted(ft, dec - wh * HOUR_MS, side="right")
            cum_w = cs[hi_idx] - cs[lo_idx]
            has_any = hi_idx > lo_idx
            out[f"cum_funding_{wh}h"] = np.where(has_any, cum_w, np.nan)
    else:
        for col in ("funding_rate", "funding_8h_equiv", "funding_interval_h",
                    "cum_funding_24h", "cum_funding_72h", "cum_funding_168h"):
            out[col] = np.nan

    return out


def _attach_oi_4h_asof(
    panel: pd.DataFrame,
    oi_5m: pd.DataFrame,
    *,
    symbol: str,
    max_oi_stale_ms: int = 3_600_000,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    """Filter raw OI <= 0 glitch rows pre-asof and attach causal base + +60m lag OI columns."""
    out = panel.copy()
    if oi_5m.empty:
        for col in ("sum_open_interest", "sum_open_interest_value", "count_long_short_ratio",
                    "oi_available_ms", "clsr_available_ms", "oi_lag60m", "clsr_lag60m"):
            out[col] = np.nan
        return out, oi_5m, {"oi_zero_glitch_rows": 0, "clsr_zero_glitch_rows": 0, "clsr_non_null_bars": 0}

    oi = oi_5m.sort_values("available_ms", kind="mergesort").drop_duplicates("create_time_ms", keep="last").copy()
    oi["available_ms"] = pd.to_numeric(oi["available_ms"], errors="raise").astype("int64")

    glitch_counts: dict[str, int] = {}
    for col in OI_VALUE_COLS:
        if col in oi.columns:
            num = pd.to_numeric(oi[col], errors="coerce")
            bad = num.notna() & (num <= 0.0)
            glitch_counts[col] = int(bad.sum())
            oi[col] = num.mask(bad, np.nan)

    def _join_col(
        col: str, *, extra_latency_ms: int, out_col: str, avail_out_col: str | None = None
    ) -> None:
        if col not in oi.columns:
            out[out_col] = np.nan
            if avail_out_col:
                out[avail_out_col] = np.nan
            return
        sub = oi.loc[oi[col].notna(), ["available_ms", col]].copy()
        if sub.empty:
            out[out_col] = np.nan
            if avail_out_col:
                out[avail_out_col] = np.nan
            return
        sub["eff_avail_ms"] = sub["available_ms"] + int(extra_latency_ms)
        sub = sub.sort_values("eff_avail_ms", kind="mergesort").drop_duplicates("eff_avail_ms", keep="last")
        m = pd.merge_asof(
            out[["decision_ms"]],
            sub[["eff_avail_ms", col]],
            left_on="decision_ms",
            right_on="eff_avail_ms",
            direction="backward",
            tolerance=max_oi_stale_ms + int(extra_latency_ms),
        )
        assert_causal_alignment(
            m["eff_avail_ms"],
            out["decision_ms"],
            label=f"{symbol}_{out_col}",
            allow_null_feature=True,
        )
        out[out_col] = m[col].to_numpy(dtype="float64")
        if avail_out_col:
            out[avail_out_col] = m["eff_avail_ms"].to_numpy(dtype="float64")

    # Base +5m conservative OI availability
    _join_col("sum_open_interest", extra_latency_ms=0, out_col="sum_open_interest", avail_out_col="oi_available_ms")
    _join_col("sum_open_interest_value", extra_latency_ms=0, out_col="sum_open_interest_value")
    _join_col("count_long_short_ratio", extra_latency_ms=0, out_col="count_long_short_ratio", avail_out_col="clsr_available_ms")
    _join_col("sum_toptrader_long_short_ratio", extra_latency_ms=0, out_col="sum_toptrader_long_short_ratio")

    # +60m extra latency columns (total +65m) for zero-reload L2 OI-latency falsification
    _join_col("sum_open_interest", extra_latency_ms=3_600_000, out_col="oi_lag60m")
    _join_col("count_long_short_ratio", extra_latency_ms=3_600_000, out_col="clsr_lag60m")

    # Detect single-bar extreme OI drop glitch (>40% drop in 4h, e.g. 2022-03-07 13h archive glitch)
    oi_s = pd.Series(out["sum_open_interest"], dtype="float64")
    oi_ratio_4h = oi_s / oi_s.shift(1)
    oi_glitch_drop = (oi_ratio_4h < 0.60) | (oi_ratio_4h > 1.80)
    out["oi_drop_glitch_flag"] = oi_glitch_drop.fillna(False).astype(bool)

    stats = {
        "oi_zero_glitch_rows": glitch_counts.get("sum_open_interest", 0),
        "clsr_zero_glitch_rows": glitch_counts.get("count_long_short_ratio", 0),
        "oi_non_null_bars": int(out["sum_open_interest"].notna().sum()),
        "clsr_non_null_bars": int(out["count_long_short_ratio"].notna().sum()),
        "toptrader_non_null_bars": int(out["sum_toptrader_long_short_ratio"].notna().sum()),
        "oi_extreme_jump_4h_bars": int(out["oi_drop_glitch_flag"].sum()),
    }
    return out, oi, stats


def build_panel_24sym_4h() -> dict[str, Any]:
    """Run ONCE under Tier 2 exclusive gate to build and cache the 24-symbol 4h panel."""
    t0 = time.monotonic()
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)

    with tier2_heavy_exclusive(timeout_s=420.0) as grant, pinned_thread_env(1):
        # Determine exact Discovery 4h grid from BTCUSDT.
        btc_probe = load_dev_dataset(
            "BTCUSDT", "klines", market_type="perp", frame="5m", tier="discovery", columns=["open_ms"]
        )
        first_open_ms = int(btc_probe["open_ms"].min())
        start_open_ms = (first_open_ms // BAR_MS) * BAR_MS
        last_open_ms = DISCOVERY_END_MS - BAR_MS
        grid_open_ms = np.arange(start_open_ms, last_open_ms + 1, BAR_MS, dtype="int64")
        grid_decision_ms = grid_open_ms + BAR_MS
        assert int(grid_decision_ms[-1]) == DISCOVERY_END_MS

        panel_parts: list[pd.DataFrame] = []
        funding_parts: list[pd.DataFrame] = []
        per_symbol_audit: dict[str, Any] = {}

        for sym in DEV_24_SYMBOLS:
            perp_5m = load_dev_dataset(
                sym,
                "klines",
                market_type="perp",
                frame="5m",
                tier="discovery",
                columns=[
                    "open_ms", "open", "high", "low", "close", "volume",
                    "quote_volume", "trade_count", "taker_buy_quote_volume", "taker_sell_quote_volume",
                ],
            )
            spot_5m = load_dev_dataset(
                sym,
                "klines",
                market_type="spot",
                frame="5m",
                tier="discovery",
                columns=[
                    "open_ms", "close", "volume", "quote_volume",
                    "taker_buy_quote_volume", "taker_sell_quote_volume",
                ],
            )
            mark_5m = load_dev_dataset(
                sym,
                "mark_klines",
                market_type="perp",
                frame="5m",
                tier="discovery",
                columns=["open_ms", "close"],
            )
            prem_5m = load_dev_dataset(
                sym,
                "premium_klines",
                market_type="perp",
                frame="5m",
                tier="discovery",
                columns=["open_ms", "close"],
            )
            oi_5m = load_open_interest(
                sym,
                tier="discovery",
                columns=[
                    "create_time_ms",
                    "sum_open_interest",
                    "sum_open_interest_value",
                    "count_long_short_ratio",
                    "count_toptrader_long_short_ratio",
                    "sum_toptrader_long_short_ratio",
                    "sum_taker_long_short_vol_ratio",
                ],
            )
            fund_raw = load_funding(
                sym,
                tier="discovery",
                columns=["funding_time_ms", "funding_rate", "interval_hours"],
            )

            # Build exact mark_klines-joined funding ledger via eval_harness.
            fund_ledger = build_funding_ledger(fund_raw, mark_5m)
            fund_ledger.insert(0, "symbol", sym)
            funding_parts.append(fund_ledger)

            # Aggregate 4h perp bars & attach spot, premium/funding, and cleaned OI.
            sym_df = _aggregate_perp_4h(perp_5m, grid_open_ms)
            sym_df.insert(0, "symbol", sym)
            sym_df, spot_stats = _attach_spot_4h_asof(sym_df, spot_5m, symbol=sym)
            sym_df = _attach_premium_and_funding_4h(sym_df, prem_5m, fund_ledger, symbol=sym)
            sym_df, oi_clean, oi_stats = _attach_oi_4h_asof(sym_df, oi_5m, symbol=sym)

            # Mandatory causal PIT tradable mask (perp + cleaned OI + spot, AND perp+spot-only diagnostic).
            grid_s = pd.Series(grid_decision_ms, dtype="int64")
            mask_full = build_pit_tradable_mask(
                perp_5m, oi_df=oi_clean, spot_df=spot_5m, eval_ms=grid_s
            )
            mask_ps = build_pit_tradable_mask(
                perp_5m, oi_df=None, spot_df=spot_5m, eval_ms=grid_s
            )
            sym_df["tradable"] = mask_full["tradable"].to_numpy(dtype=bool)
            sym_df["pit_reason"] = mask_full["reason"].astype(str).to_numpy()
            sym_df["tradable_perp_spot"] = mask_ps["tradable"].to_numpy(dtype=bool)
            sym_df["pit_reason_ps"] = mask_ps["reason"].astype(str).to_numpy()

            # Causal next-bar open price (k+1 open >= decision_ms) for clean forward return checks.
            sym_df["next_open_ms"] = sym_df["open_ms"].shift(-1)
            sym_df["next_open"] = sym_df["open"].shift(-1)
            sym_df["next_tradable_ps"] = sym_df["tradable_perp_spot"].shift(-1).fillna(False).astype(bool)

            # Trailing causal realized volatility (7d = 42 bars, 30d = 180 bars on 4h grid, daily-scaled)
            # Only computed from valid prices; NaN when non-tradable perp_spot.
            c_clean = pd.Series(
                np.where(sym_df["tradable_perp_spot"], sym_df["close"], np.nan), dtype="float64"
            )
            log_r = np.log(c_clean / c_clean.shift(1))
            sym_df["rvol_7d"] = log_r.rolling(42, min_periods=14).std() * np.sqrt(6.0)
            sym_df["rvol_30d"] = log_r.rolling(180, min_periods=42).std() * np.sqrt(6.0)

            panel_parts.append(sym_df)

            act_idx = np.flatnonzero(sym_df["tradable"].to_numpy())
            first_utc = (
                dt.datetime.fromtimestamp(int(grid_decision_ms[act_idx[0]]) / 1000.0, tz=dt.UTC).isoformat()
                if len(act_idx) else None
            )
            last_utc = (
                dt.datetime.fromtimestamp(int(grid_decision_ms[act_idx[-1]]) / 1000.0, tz=dt.UTC).isoformat()
                if len(act_idx) else None
            )
            per_symbol_audit[sym] = {
                "tradable_bars": int(sym_df["tradable"].sum()),
                "tradable_ps_bars": int(sym_df["tradable_perp_spot"].sum()),
                "total_bars": len(sym_df),
                "first_tradable_utc": first_utc,
                "last_tradable_utc": last_utc,
                "pit_reason_counts": {
                    str(k): int(v) for k, v in mask_full["reason"].value_counts().to_dict().items()
                },
                "spot_stats": spot_stats,
                "oi_stats": oi_stats,
                "funding_settlements": len(fund_ledger),
                "funding_stale_marks": int(fund_ledger["mark_stale"].sum()) if len(fund_ledger) else 0,
                "funding_intervals": {
                    str(int(k)): int(v)
                    for k, v in fund_ledger["interval_hours"].dropna().value_counts().to_dict().items()
                },
            }

        full_panel = pd.concat(panel_parts, ignore_index=True)
        full_funding = pd.concat(funding_parts, ignore_index=True)

        full_panel.to_parquet(PANEL_PATH, index=False)
        full_funding.to_parquet(FUNDING_PATH, index=False)

        # Cross-sectional audit of 2022-03-07 13h OI drop glitch & tradable universe counts by year.
        dt_dec = pd.to_datetime(full_panel["decision_ms"], unit="ms", utc=True)
        full_panel["year"] = dt_dec.dt.year
        eval_panel = full_panel.loc[full_panel["year"] >= 2022]

        mar7_mask = (
            (full_panel["decision_ms"] >= int(pd.Timestamp("2022-03-07T12:00:00Z").value // 10**6))
            & (full_panel["decision_ms"] <= int(pd.Timestamp("2022-03-08T12:00:00Z").value // 10**6))
        )
        mar7_sub = full_panel.loc[mar7_mask]
        mar7_by_ts = (
            mar7_sub.groupby("decision_ms")
            .agg(
                n_tradable=("tradable", "sum"),
                n_oi_valid=("sum_open_interest", lambda s: int(s.notna().sum())),
                n_clsr_valid=("count_long_short_ratio", lambda s: int(s.notna().sum())),
                n_oi_glitch=("oi_drop_glitch_flag", "sum"),
            )
            .reset_index()
        )
        mar7_summary = [
            {
                "decision_utc": dt.datetime.fromtimestamp(int(r["decision_ms"]) / 1000.0, tz=dt.UTC).isoformat(),
                "n_tradable": int(r["n_tradable"]),
                "n_oi_valid": int(r["n_oi_valid"]),
                "n_clsr_valid": int(r["n_clsr_valid"]),
                "n_oi_glitch": int(r["n_oi_glitch"]),
            }
            for _, r in mar7_by_ts.iterrows()
        ]

        # CLSR coverage by year (2022/2023/2024) among tradable_perp_spot bars
        clsr_cov_by_year = {}
        for yr in (2022, 2023, 2024):
            ys = eval_panel.loc[(eval_panel["year"] == yr) & eval_panel["tradable_perp_spot"]]
            by_ts = ys.groupby("decision_ms")["count_long_short_ratio"].apply(lambda s: int(s.notna().sum()))
            clsr_cov_by_year[str(yr)] = {
                "tradable_ps_rows": len(ys),
                "clsr_non_null_pct": round(100.0 * float(ys["count_long_short_ratio"].notna().mean()), 2),
                "median_coins_with_clsr": float(by_ts.median()) if len(by_ts) else 0.0,
                "min_coins_with_clsr": int(by_ts.min()) if len(by_ts) else 0,
            }

        audit = {
            "schema_version": "1.0",
            "generated_utc": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tier": "discovery",
            "discovery_end_ms": int(DISCOVERY_END_MS),
            "grant": {
                "tier": grant.tier,
                "mem_available_mib": grant.mem_available_mib,
                "max_workers": grant.max_workers,
            },
            "panel_path": str(PANEL_PATH),
            "funding_path": str(FUNDING_PATH),
            "n_symbols": len(DEV_24_SYMBOLS),
            "symbols": list(DEV_24_SYMBOLS),
            "n_timestamps": len(grid_open_ms),
            "total_panel_rows": len(full_panel),
            "total_funding_rows": len(full_funding),
            "elapsed_s": round(time.monotonic() - t0, 2),
            "clsr_coverage_by_year": clsr_cov_by_year,
            "mar7_2022_oi_glitch_audit": mar7_summary,
            "per_symbol": per_symbol_audit,
        }
        AUDIT_PATH.write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")
        return audit


def main() -> None:
    audit = build_panel_24sym_4h()
    print(
        f"Built {audit['panel_path']} ({audit['total_panel_rows']} rows, "
        f"{audit['n_symbols']} syms x {audit['n_timestamps']} bars, "
        f"funding={audit['total_funding_rows']} rows, elapsed={audit['elapsed_s']}s)"
    )
    print("CLSR coverage by year:", audit["clsr_coverage_by_year"])
    print("MATIC audit:", audit["per_symbol"]["MATICUSDT"])
    print("FTM audit:", audit["per_symbol"]["FTMUSDT"])
    print("SOL audit:", audit["per_symbol"]["SOLUSDT"])


if __name__ == "__main__":
    main()
