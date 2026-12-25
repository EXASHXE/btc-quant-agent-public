"""Causal 1h discovery panel builder for BTCUSDT, ETHUSDT, SOLUSDT (FAM-04)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.dev_loader import (
    FRAME_MS,
    load_dev_dataset,
    load_funding,
    load_ohlcv,
    load_open_interest,
)

MAJORS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
HOUR_MS: int = FRAME_MS["1h"]
EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W1-L4-RV")


def _resample_klines_to_1h(df: pd.DataFrame, *, prefix: str, include_flow: bool) -> pd.DataFrame:
    """Strictly causal aggregation of 5m klines into 1h bars [H, H+1h)."""
    if df.empty:
        return pd.DataFrame()
    d = df.sort_values("open_ms").copy()
    d["bar_open_ms"] = (d["open_ms"] // HOUR_MS) * HOUR_MS
    # Strictly drop any 5m bar whose available_ms exceeds the 1h bar close_ms (causal guard)
    d = d.loc[d["available_ms"] <= (d["bar_open_ms"] + HOUR_MS)].copy()
    agg: dict[str, str] = {
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "available_ms": "max",
        "open_ms": "count",
    }
    if include_flow:
        agg.update(
            {
                "volume": "sum",
                "quote_volume": "sum",
                "trade_count": "sum",
                "taker_buy_volume": "sum",
                "taker_buy_quote_volume": "sum",
                "taker_sell_volume": "sum",
                "taker_sell_quote_volume": "sum",
            }
        )
    out = d.groupby("bar_open_ms", as_index=False).agg(agg)
    out = out.rename(
        columns={
            "bar_open_ms": "open_ms",
            "open_ms": f"{prefix}_n5m",
            "available_ms": f"{prefix}_src_avail_ms",
        }
    )
    out["close_ms"] = out["open_ms"] + HOUR_MS
    out["available_ms"] = out["close_ms"]
    assert (out[f"{prefix}_src_avail_ms"] <= out["available_ms"]).all(), (
        f"Causality violation in {prefix} resampling"
    )
    rename_cols = {}
    for col in out.columns:
        if col not in ("open_ms", "close_ms", "available_ms", f"{prefix}_n5m", f"{prefix}_src_avail_ms"):
            rename_cols[col] = f"{prefix}_{col}"
    out = out.rename(columns=rename_cols)
    return out.drop(columns=[f"{prefix}_src_avail_ms"])


def build_symbol_1h_and_funding(symbol: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Load discovery-tier data for one major and build causal 1h panel + funding ledger."""
    perp_5m = load_ohlcv(symbol, frame="5m", market_type="perp", tier="discovery")
    spot_5m = load_ohlcv(symbol, frame="5m", market_type="spot", tier="discovery")
    mark_5m = load_dev_dataset(symbol, "mark_klines", market_type="perp", frame="5m", tier="discovery")
    prem_5m = load_dev_dataset(symbol, "premium_klines", market_type="perp", frame="5m", tier="discovery")
    oi_5m = load_open_interest(symbol, tier="discovery")
    fund_raw = load_funding(symbol, tier="discovery")

    # 1) Resample 5m bars to 1h
    perp_1h = _resample_klines_to_1h(perp_5m, prefix="perp", include_flow=True)
    spot_1h = _resample_klines_to_1h(spot_5m, prefix="spot", include_flow=True)
    mark_1h = _resample_klines_to_1h(mark_5m, prefix="mark", include_flow=False)
    prem_1h = _resample_klines_to_1h(prem_5m, prefix="prem", include_flow=False)

    # Full hourly grid from perp_1h
    base = perp_1h.sort_values("open_ms").reset_index(drop=True)
    for other in (spot_1h, mark_1h, prem_1h):
        cols = [c for c in other.columns if c not in ("close_ms", "available_ms")]
        base = base.merge(other[cols], on="open_ms", how="left")

    # 2) Causal as-of join OI metrics (oi.available_ms <= decision_ms = base.available_ms)
    oi_sorted = oi_5m.sort_values("available_ms").drop_duplicates("available_ms", keep="last").copy()
    oi_cols = [
        "available_ms",
        "sum_open_interest",
        "sum_open_interest_value",
        "count_toptrader_long_short_ratio",
        "sum_toptrader_long_short_ratio",
        "count_long_short_ratio",
        "sum_taker_long_short_vol_ratio",
    ]
    oi_ren = oi_sorted[oi_cols].rename(
        columns={
            "available_ms": "oi_avail_ms",
            "sum_open_interest": "oi_contracts",
            "sum_open_interest_value": "oi_usd",
            "count_toptrader_long_short_ratio": "top_ls_count_ratio",
            "sum_toptrader_long_short_ratio": "top_ls_pos_ratio",
            "count_long_short_ratio": "global_ls_count_ratio",
            "sum_taker_long_short_vol_ratio": "taker_ls_vol_ratio",
        }
    )
    base = pd.merge_asof(
        base.sort_values("available_ms"),
        oi_ren.sort_values("oi_avail_ms"),
        left_on="available_ms",
        right_on="oi_avail_ms",
        direction="backward",
        tolerance=HOUR_MS,
    )
    valid_oi = base["oi_avail_ms"].notna()
    assert (base.loc[valid_oi, "oi_avail_ms"] <= base.loc[valid_oi, "available_ms"]).all()

    # 3) Funding ledger: join mark_klines (since funding.mark_price is 100% null)
    # Snap funding_time_ms to nearest 1h boundary for exact mark-price lookup at settlement,
    # while keeping exact funding_time_ms and available_ms intact.
    fund = fund_raw.sort_values("funding_time_ms").drop_duplicates("funding_time_ms", keep="last").copy()
    fund["symbol"] = symbol
    fund["settle_hour_ms"] = ((fund["funding_time_ms"] + 30_000) // HOUR_MS) * HOUR_MS
    # Causal mark price at settlement: use mark_5m bar with available_ms <= settle_hour_ms (close of bar ending at settle_hour)
    mark_ref = (
        mark_5m[["available_ms", "close"]]
        .rename(columns={"available_ms": "mark_avail_ms", "close": "mark_price_joined"})
        .sort_values("mark_avail_ms")
    )
    fund = pd.merge_asof(
        fund.sort_values("funding_time_ms"),
        mark_ref,
        left_on="funding_time_ms",
        right_on="mark_avail_ms",
        direction="backward",
        tolerance=HOUR_MS,
    )
    fund["mark_price"] = fund["mark_price_joined"]
    fund["rate_per_8h"] = fund["funding_rate"] * (8.0 / fund["interval_hours"].astype(float))
    fund["rate_per_1h"] = fund["funding_rate"] / fund["interval_hours"].astype(float)

    # 4) Causal funding features aligned to 1h decision_ms (= base.available_ms)
    # Use cumulative funding sum up to available_ms so trailing 24h/72h/168h funding cashflow is exact & cadence-invariant.
    fund["cum_funding"] = fund["funding_rate"].cumsum()
    fund_feat = fund[
        ["available_ms", "funding_rate", "interval_hours", "rate_per_8h", "cum_funding"]
    ].rename(
        columns={
            "available_ms": "fund_avail_ms",
            "funding_rate": "last_funding_rate",
            "interval_hours": "funding_interval_h",
            "rate_per_8h": "funding_rate_8h_norm",
            "cum_funding": "cum_funding_settled",
        }
    )
    base = pd.merge_asof(
        base.sort_values("available_ms"),
        fund_feat.sort_values("fund_avail_ms"),
        left_on="available_ms",
        right_on="fund_avail_ms",
        direction="backward",
    )
    valid_f = base["fund_avail_ms"].notna()
    assert (base.loc[valid_f, "fund_avail_ms"] <= base.loc[valid_f, "available_ms"]).all()
    base["cum_funding_settled"] = base["cum_funding_settled"].fillna(0.0)
    base["fund_sum_24h"] = base["cum_funding_settled"] - base["cum_funding_settled"].shift(24)
    base["fund_sum_72h"] = base["cum_funding_settled"] - base["cum_funding_settled"].shift(72)
    base["fund_sum_168h"] = base["cum_funding_settled"] - base["cum_funding_settled"].shift(168)

    # 5) Derived per-symbol causal features (zero future info)
    base["ret_1h"] = base["perp_close"].pct_change(1)
    base["log_ret_1h"] = np.log(base["perp_close"] / base["perp_close"].shift(1))
    base["spot_perp_basis"] = (base["perp_close"] - base["spot_close"]) / base["spot_close"]
    base["prem_mean_24h"] = base["prem_close"].rolling(24, min_periods=12).mean()
    base["prem_mean_72h"] = base["prem_close"].rolling(72, min_periods=24).mean()
    base["prem_mean_168h"] = base["prem_close"].rolling(168, min_periods=48).mean()

    # Normalized CVD (quote-volume weighted taker imbalance)
    eps = 1e-12
    base["perp_signed_qv"] = base["perp_taker_buy_quote_volume"] - base["perp_taker_sell_quote_volume"]
    base["spot_signed_qv"] = base["spot_taker_buy_quote_volume"] - base["spot_taker_sell_quote_volume"]
    for w in (24, 72, 168):
        p_signed = base["perp_signed_qv"].rolling(w, min_periods=w // 2).sum()
        p_tot = base["perp_quote_volume"].rolling(w, min_periods=w // 2).sum()
        s_signed = base["spot_signed_qv"].rolling(w, min_periods=w // 2).sum()
        s_tot = base["spot_quote_volume"].rolling(w, min_periods=w // 2).sum()
        base[f"perp_cvd_{w}h"] = p_signed / (p_tot + eps)
        base[f"spot_cvd_{w}h"] = s_signed / (s_tot + eps)
        base[f"spot_minus_perp_cvd_{w}h"] = base[f"spot_cvd_{w}h"] - base[f"perp_cvd_{w}h"]
        base[f"spot_share_{w}h"] = s_tot / (s_tot + p_tot + eps)
        base[f"oi_chg_{w}h"] = base["oi_contracts"] / base["oi_contracts"].shift(w) - 1.0
        base[f"oi_usd_chg_{w}h"] = base["oi_usd"] / base["oi_usd"].shift(w) - 1.0

    # Realized volatility (hourly log return std * sqrt(24) = daily vol)
    base["rvol_168h"] = base["log_ret_1h"].rolling(168, min_periods=72).std() * np.sqrt(24.0)
    base["log_top_ls"] = np.log(base["top_ls_pos_ratio"].clip(lower=1e-6))
    base["log_global_ls"] = np.log(base["global_ls_count_ratio"].clip(lower=1e-6))
    base["symbol"] = symbol

    return base, fund


def build_and_cache_majors(force: bool = False) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame]]:
    """Build or load cached discovery 1h panels & funding tables for BTC, ETH, SOL."""
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    panels: dict[str, pd.DataFrame] = {}
    fundings: dict[str, pd.DataFrame] = {}
    need_build = force or any(
        not (EVIDENCE_DIR / f"majors_1h_{s}.parquet").is_file()
        or not (EVIDENCE_DIR / f"funding_{s}.parquet").is_file()
        for s in MAJORS
    )
    if not need_build:
        for s in MAJORS:
            panels[s] = pd.read_parquet(EVIDENCE_DIR / f"majors_1h_{s}.parquet")
            fundings[s] = pd.read_parquet(EVIDENCE_DIR / f"funding_{s}.parquet")
        return panels, fundings

    with tier1_light_slot(requested_workers=2, timeout_s=300.0), pinned_thread_env(1):
        for s in MAJORS:
            p_df, f_df = build_symbol_1h_and_funding(s)
            p_df.to_parquet(EVIDENCE_DIR / f"majors_1h_{s}.parquet", index=False)
            f_df.to_parquet(EVIDENCE_DIR / f"funding_{s}.parquet", index=False)
            panels[s] = p_df
            fundings[s] = f_df
    return panels, fundings


if __name__ == "__main__":
    panels, fundings = build_and_cache_majors(force=True)
    for sym in MAJORS:
        p = panels[sym]
        f = fundings[sym]
        print(
            f"{sym}: 1h_rows={len(p)}, open_range=[{pd.to_datetime(p.open_ms.min(), unit='ms', utc=True)} .. "
            f"{pd.to_datetime(p.open_ms.max(), unit='ms', utc=True)}], "
            f"missing_oi={p.oi_contracts.isna().mean():.4f}, "
            f"missing_spot={p.spot_close.isna().mean():.4f}, "
            f"fund_rows={len(f)}, fund_mark_null={f.mark_price.isna().mean():.4f}"
        )
