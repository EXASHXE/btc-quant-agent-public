"""Read-only Cross-Wave Orthogonality & Standardized Hourly MTM Audit (0 trials).

Discovery 2022-01-01..2024-12-31 ONLY across all 7 L2 survivors:
  T15, T16, T03, T12, T11, T09, T10.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.dev_loader import DISCOVERY_END_MS, load_dev_dataset
from quant_research.step4.lanes.common.eval_harness import (
    HOUR_MS,
    FundingLedger,
    simulate_l2_trades,
)
from quant_research.step4.lanes.common.l3_simulator import (
    _max_drawdown_pair,
    _worst_rolling_dd,
    estimate_effective_trials_meff,
)

SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
STRATEGIES: tuple[str, ...] = ("T15", "T16", "T03", "T12", "T11", "T09", "T10")
EVAL_START_MS = int(dt.datetime(2022, 1, 1, 0, 0, tzinfo=dt.UTC).timestamp() * 1000)
EVAL_END_MS = int(DISCOVERY_END_MS)  # 2025-01-01T00:00:00Z exclusive

OI_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W1-L2-OI")
SYN1_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W2-SYN1-CROSS")
PA2_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W2-PA2-VOL-BREAKOUT")
PA1_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W2-PA1-PULLBACK")
OUT_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-COMMON")


def _resample_5m_ohlc_1h(df: pd.DataFrame) -> pd.DataFrame:
    work = df.copy()
    work["hour_open_ms"] = (work["open_ms"].astype("int64") // HOUR_MS) * HOUR_MS
    work["hour_close_ms"] = work["hour_open_ms"] + HOUR_MS
    work = work.loc[work["available_ms"] <= work["hour_close_ms"]].sort_values("open_ms", kind="mergesort")
    agg = work.groupby("hour_open_ms", sort=True, as_index=False).agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        close_ms=("hour_close_ms", "first"),
    )
    return agg.rename(columns={"hour_open_ms": "open_ms"}).reset_index(drop=True)


def _load_discovery_bars_and_ledgers() -> tuple[dict[str, pd.DataFrame], dict[str, FundingLedger]]:
    bars_1h: dict[str, pd.DataFrame] = {}
    ledgers: dict[str, FundingLedger] = {}
    with tier1_light_slot(requested_workers=2, timeout_s=300.0), pinned_thread_env(1):
        for sym in SYMBOLS:
            kl5 = load_dev_dataset(
                sym, "klines", market_type="perp", frame="5m", tier="discovery",
                columns=["open_ms", "open", "high", "low", "close"],
            )
            mk5 = load_dev_dataset(
                sym, "mark_klines", market_type="perp", frame="5m", tier="discovery",
                columns=["open_ms", "close"],
            )
            fund = load_dev_dataset(
                sym, "funding", market_type="perp", frame="settlement", tier="discovery",
                columns=["funding_time_ms", "funding_rate", "interval_hours"],
            )
            b1 = _resample_5m_ohlc_1h(kl5)
            bars_1h[sym] = b1.loc[
                (b1["open_ms"] >= EVAL_START_MS) & (b1["open_ms"] < EVAL_END_MS)
            ].reset_index(drop=True)
            ledgers[sym] = FundingLedger.from_frames(fund, mk5)
    return bars_1h, ledgers


def _reconstruct_t03_readonly(ledgers: dict[str, FundingLedger]) -> tuple[dict[str, pd.DataFrame], dict[str, Any]]:
    from quant_research.step4.lanes.w1_l2_oi.data import (
        add_oi_features,
        attach_oi_asof,
        load_raw_symbol_discovery,
        resample_klines_5m,
    )
    from quant_research.step4.lanes.w1_l2_oi.l2_experiment import signal_t03_clsr_unwind

    saved = json.loads((OI_DIR / "l2_trials_T03_T04.json").read_text(encoding="utf-8"))["trials"]["T03"]["per_symbol"]
    with tier1_light_slot(requested_workers=2, timeout_s=300.0), pinned_thread_env(1):
        raw = {sym: load_raw_symbol_discovery(sym) for sym in SYMBOLS}
        base_bars = {sym: resample_klines_5m(raw[sym]["kl5"], freq="1h") for sym in SYMBOLS}

    sim_kw = {
        "cost_bp_per_side": 10.0,
        "vol_lookback_bars": 168,
        "vol_floor_pct": 0.002,
        "exit_on_flat": False,
        "exit_on_flip": True,
        "hold_bars": 72,
    }
    out: dict[str, pd.DataFrame] = {}
    verif: dict[str, Any] = {}
    for sym in SYMBOLS:
        bars_1h = base_bars[sym]
        sim_bars = bars_1h[["bar_open_ms", "decision_ms", "open", "close"]].rename(
            columns={"bar_open_ms": "open_ms", "decision_ms": "close_ms"}
        )
        df_feat = add_oi_features(attach_oi_asof(bars_1h, raw[sym]["oi5"], extra_oi_latency_ms=0), freq="1h")
        res = simulate_l2_trades(sim_bars, signal_t03_clsr_unwind(df_feat), funding_ledger=ledgers[sym], **sim_kw)
        out[sym] = res.trades
        ref = saved[sym]["baseline"]
        diff_r = abs(res.metrics["net_R"] - float(ref["net_R"]))
        diff_n = abs(res.metrics["trades"] - int(ref["trades"]))
        assert diff_n == 0 and diff_r <= 0.05, (
            f"T03 mismatch {sym}: n={res.metrics['trades']} R={res.metrics['net_R']:.3f} vs ref n={ref['trades']} R={ref['net_R']}"
        )
        verif[sym] = {"trades": res.metrics["trades"], "ref_trades": int(ref["trades"]), "net_R_diff": round(diff_r, 4)}
    return out, verif


def _load_split_by_symbol(df: pd.DataFrame) -> dict[str, pd.DataFrame]:
    return {
        sym: df.loc[df["symbol"] == sym].sort_values("entry_ms", kind="mergesort").reset_index(drop=True)
        for sym in SYMBOLS
    }


def _load_all_survivor_trades(ledgers: dict[str, FundingLedger]) -> tuple[dict[str, dict[str, pd.DataFrame]], dict[str, Any]]:
    trades: dict[str, dict[str, pd.DataFrame]] = {}
    t03, t03_verif = _reconstruct_t03_readonly(ledgers)
    trades["T03"] = t03
    trades["T15"] = {sym: pd.read_csv(SYN1_DIR / f"T15_{sym}_trades.csv") for sym in SYMBOLS}
    trades["T16"] = {sym: pd.read_csv(SYN1_DIR / f"T16_{sym}_trades.csv") for sym in SYMBOLS}
    trades["T11"] = _load_split_by_symbol(pd.read_parquet(PA2_DIR / "T11_RV_TERM_CLV_1H_14D_trades.parquet"))
    trades["T12"] = _load_split_by_symbol(pd.read_parquet(PA2_DIR / "T12_BREADTH_VOL_EXP_1H_3D_trades.parquet"))
    trades["T09"] = _load_split_by_symbol(pd.read_parquet(PA1_DIR / "t09_trades.parquet"))
    trades["T10"] = _load_split_by_symbol(pd.read_parquet(PA1_DIR / "t10_trades.parquet"))
    return trades, {"T03_reconstruction_verif": t03_verif}


def _build_hourly_mtm(trades_df: pd.DataFrame, bars_1h: pd.DataFrame) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Exact hourly MTM (net_pct, net_R, pos_side) reconciled to trade totals."""
    open_ms = bars_1h["open_ms"].to_numpy(dtype="int64")
    closes = bars_1h["close"].to_numpy(dtype="float64")
    n = len(open_ms)
    h_pct = np.zeros(n, dtype="float64")
    h_r = np.zeros(n, dtype="float64")
    h_pos = np.zeros(n, dtype="int8")
    if trades_df.empty:
        return h_pct, h_r, h_pos

    for row in trades_df.itertuples(index=False):
        ent_ms = int(row.entry_ms)
        ext_ms = int(row.exit_ms)
        side = int(row.side)
        risk = float(row.unit_risk_pct)
        entry_px = float(row.entry_price)
        net_pct = float(row.net_pct)
        cost_pct = float(row.cost_pct)
        fund_pct = float(row.funding_pct)

        i0 = int(np.searchsorted(open_ms, ent_ms, side="left"))
        i1 = int(np.searchsorted(open_ms, ext_ms, side="left"))
        i0 = max(0, min(i0, n - 1))
        i1 = max(i0 + 1, min(i1, n))
        h_pos[i0:i1] = side

        k_len = i1 - i0
        if k_len == 1:
            inc = np.array([net_pct], dtype="float64")
        else:
            px_path = np.empty(k_len + 1, dtype="float64")
            px_path[0] = entry_px
            px_path[1:k_len] = closes[i0 : i1 - 1]
            px_path[k_len] = float(row.exit_price)
            inc = float(side) * np.diff(px_path) / entry_px
            inc[0] -= 0.5 * cost_pct
            inc[-1] -= 0.5 * cost_pct
            inc += fund_pct / float(k_len)
            inc[-1] += net_pct - float(np.sum(inc))

        h_pct[i0:i1] += inc
        h_r[i0:i1] += inc / risk
    return h_pct, h_r, h_pos


def _daily_sharpe(s: pd.Series) -> float:
    sd = float(s.std(ddof=1))
    return float((s.mean() / sd) * math.sqrt(365.0)) if sd > 0.0 else 0.0


def _underwater_dd(series: np.ndarray) -> np.ndarray:
    eq = np.cumsum(series)
    peak = np.maximum(0.0, np.maximum.accumulate(eq))
    return peak - eq


def run_cross_wave_audit() -> dict[str, Any]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    bars_1h, ledgers = _load_discovery_bars_and_ledgers()
    trades_all, verif_meta = _load_all_survivor_trades(ledgers)

    dt_index = pd.to_datetime(bars_1h["BTCUSDT"]["open_ms"], unit="ms", utc=True)
    n_h = len(dt_index)

    h_pct_map: dict[str, np.ndarray] = {}
    h_r_map: dict[str, np.ndarray] = {}
    pos_sym: dict[str, dict[str, np.ndarray]] = {}
    table_rows: list[dict[str, Any]] = []
    reconcile_errors: dict[str, float] = {}

    for strat in STRATEGIES:
        p_pct = np.zeros(n_h, dtype="float64")
        p_r = np.zeros(n_h, dtype="float64")
        conc = np.zeros(n_h, dtype="int32")
        gross = np.zeros(n_h, dtype="float64")
        n_trades = 0
        pos_sym[strat] = {}
        max_err = 0.0
        for sym in SYMBOLS:
            tdf = trades_all[strat][sym]
            n_trades += len(tdf)
            hp, hr, hpos = _build_hourly_mtm(tdf, bars_1h[sym])
            if not tdf.empty:
                err_p = abs(float(np.sum(hp)) - float(tdf["net_pct"].sum()))
                err_r = abs(float(np.sum(hr)) - float(tdf["net_R"].sum()))
                max_err = max(max_err, err_p, err_r)
                assert err_p < 1e-8 and err_r < 1e-7, f"Reconcile fail {strat}/{sym}: {err_p}, {err_r}"
            p_pct += hp / 3.0
            p_r += hr / 3.0
            act = (hpos != 0).astype("int32")
            conc += act
            gross += act.astype("float64") / 3.0
            pos_sym[strat][sym] = hpos
        reconcile_errors[strat] = float(max_err)
        h_pct_map[strat] = p_pct
        h_r_map[strat] = p_r

        net_pct = float(np.sum(p_pct))
        net_r = float(np.sum(p_r))
        mdd_pct, _ = _max_drawdown_pair(p_pct)
        mdd_r, _ = _max_drawdown_pair(p_r)
        rdd = (net_r / mdd_r) if mdd_r > 0.0 else None
        d_pct = pd.Series(p_pct, index=dt_index).resample("1D").sum()
        d_r = pd.Series(p_r, index=dt_index).resample("1D").sum()
        w90_dd = _worst_rolling_dd(p_pct, 90 * 24)
        yr_r = {str(yr): round(float(d_r.loc[d_r.index.year == yr].sum()), 2) for yr in (2022, 2023, 2024)}
        yr_pct = {str(yr): round(float(d_pct.loc[d_pct.index.year == yr].sum() * 100.0), 2) for yr in (2022, 2023, 2024)}

        table_rows.append(
            {
                "strategy": strat,
                "trades": n_trades,
                "net_pct": round(net_pct * 100.0, 2),
                "net_R": round(net_r, 2),
                "mtm_R_over_DD": round(rdd, 2) if rdd is not None else None,
                "mtm_max_dd_pct": round(mdd_pct * 100.0, 2),
                "mtm_max_dd_R": round(mdd_r, 2),
                "daily_sharpe_pct": round(_daily_sharpe(d_pct), 2),
                "daily_sharpe_1R": round(_daily_sharpe(d_r), 2),
                "worst_90d_dd_pct": round(w90_dd * 100.0, 2),
                "yr_mtm_R": yr_r,
                "yr_mtm_pct": yr_pct,
                "avg_gross_exp_pct": round(float(np.mean(gross) * 100.0), 1),
                "max_concurrent_legs": int(np.max(conc)),
            }
        )

    df_h_pct = pd.DataFrame(h_pct_map, index=dt_index)
    df_h_r = pd.DataFrame(h_r_map, index=dt_index)
    df_d_pct = df_h_pct.resample("1D").sum()
    df_d_r = df_h_r.resample("1D").sum()
    df_w_pct = df_h_pct.resample("1W").sum()
    df_w_r = df_h_r.resample("1W").sum()

    # Active-hour Jaccard overlap & same-direction overlap across all 3 majors.
    jaccard: dict[str, dict[str, float]] = {a: {} for a in STRATEGIES}
    same_dir: dict[str, dict[str, float]] = {a: {} for a in STRATEGIES}
    for a in STRATEGIES:
        for b in STRATEGIES:
            inter = union = same = 0
            for sym in SYMBOLS:
                pa, pb = pos_sym[a][sym], pos_sym[b][sym]
                aa, ab = pa != 0, pb != 0
                inter += int(np.sum(aa & ab))
                union += int(np.sum(aa | ab))
                same += int(np.sum(aa & ab & (pa == pb)))
            jaccard[a][b] = round(inter / union, 3) if union > 0 else 0.0
            same_dir[a][b] = round(same / union, 3) if union > 0 else 0.0

    # Co-drawdown matrix: conditional mean DD of sleeve B (%) when sleeve A is in worst 10% DD.
    dd_mat = pd.DataFrame({s: _underwater_dd(h_pct_map[s]) for s in STRATEGIES}, index=dt_index)
    dd_corr = dd_mat.corr().round(3).to_dict()
    cond_dd_pct: dict[str, dict[str, float]] = {a: {} for a in STRATEGIES}
    cond_dd_frac_of_max: dict[str, dict[str, float]] = {a: {} for a in STRATEGIES}
    max_dds = {s: max(float(dd_mat[s].max()), 1e-12) for s in STRATEGIES}
    for a in STRATEGIES:
        da = dd_mat[a].to_numpy(dtype="float64")
        q90 = float(np.quantile(da, 0.90))
        mask = da >= q90
        for b in STRATEGIES:
            db = dd_mat[b].to_numpy(dtype="float64")
            mean_b = float(np.mean(db[mask])) if mask.any() else 0.0
            cond_dd_pct[a][b] = round(mean_b * 100.0, 2)
            cond_dd_frac_of_max[a][b] = round(mean_b / max_dds[b], 3)

    # Exact M_eff across all 7 survivors.
    meff = {
        "daily_net_R": estimate_effective_trials_meff(df_d_r),
        "weekly_net_R": estimate_effective_trials_meff(df_w_r),
        "daily_net_pct": estimate_effective_trials_meff(df_d_pct),
        "weekly_net_pct": estimate_effective_trials_meff(df_w_pct),
    }

    # Naive 1/7 EW benchmark (diagnostic only, 0 tuning).
    ew7_pct = df_h_pct.mean(axis=1).to_numpy(dtype="float64")
    ew7_r = df_h_r.mean(axis=1).to_numpy(dtype="float64")
    ew7_d_r = df_d_r.mean(axis=1)
    ew7_mdd_p, _ = _max_drawdown_pair(ew7_pct)
    ew7_mdd_r, _ = _max_drawdown_pair(ew7_r)
    ew7_diag = {
        "members": list(STRATEGIES),
        "net_pct": round(float(ew7_pct.sum() * 100.0), 2),
        "net_R": round(float(ew7_r.sum()), 2),
        "mtm_max_dd_pct": round(ew7_mdd_p * 100.0, 2),
        "mtm_max_dd_R": round(ew7_mdd_r, 2),
        "mtm_R_over_DD": round(float(ew7_r.sum() / ew7_mdd_r), 2) if ew7_mdd_r > 0 else None,
        "daily_sharpe_1R": round(_daily_sharpe(ew7_d_r), 2),
        "daily_sharpe_pct": round(_daily_sharpe(df_d_pct.mean(axis=1)), 2),
        "worst_90d_dd_pct": round(_worst_rolling_dd(ew7_pct, 90 * 24) * 100.0, 2),
        "yr_mtm_R": {str(yr): round(float(ew7_d_r.loc[ew7_d_r.index.year == yr].sum()), 2) for yr in (2022, 2023, 2024)},
    }

    out = {
        "audit": "Cross-Wave Orthogonality & Standardized Hourly MTM Audit (0 trials)",
        "tier": "discovery",
        "eval_window": "2022-01-01..2024-12-31",
        "strategies": list(STRATEGIES),
        "verification": {**verif_meta, "max_mtm_reconcile_err": reconcile_errors},
        "standardized_mtm_table": table_rows,
        "naive_ew7_diagnostic": ew7_diag,
        "m_eff": meff,
        "corr_daily_net_R": df_d_r.corr().round(3).to_dict(),
        "corr_weekly_net_R": df_w_r.corr().round(3).to_dict(),
        "corr_daily_net_pct": df_d_pct.corr().round(3).to_dict(),
        "corr_weekly_net_pct": df_w_pct.corr().round(3).to_dict(),
        "active_hour_jaccard": jaccard,
        "active_hour_same_dir": same_dir,
        "drawdown_corr": dd_corr,
        "cond_dd_pct_when_row_in_worst_10pct": cond_dd_pct,
        "cond_dd_frac_of_max_when_row_in_worst_10pct": cond_dd_frac_of_max,
    }
    (OUT_DIR / "cross_wave_orthogonality.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    _write_markdown(out, OUT_DIR / "cross_wave_orthogonality.md")
    return out


def _md_matrix(mat: dict[str, dict[str, float]], keys: tuple[str, ...], fmt: str = ".3f") -> str:
    hdr = "| | " + " | ".join(keys) + " |"
    sep = "|---|" + "|".join("---:" for _ in keys) + "|"
    lines = [hdr, sep]
    for r in keys:
        vals = " | ".join(f"{mat[r][c]:{fmt}}" for c in keys)
        lines.append(f"| **{r}** | {vals} |")
    return "\n".join(lines)


def _write_markdown(data: dict[str, Any], path: Path) -> None:
    lines = [
        "# Cross-Wave Orthogonality & Standardized Hourly MTM Audit (0 Trials)",
        "",
        f"- **Tier / Window**: `{data['tier']}` (`{data['eval_window']}`), 1x fixed notional EW-3M & vol-normalized 1R, hourly MTM reconciled to `<1e-8`.",
        (
            f"- **M_eff (eigenvalue PR)**: daily `net_R` = **{data['m_eff']['daily_net_R']['m_eff']:.3f}** (avg_corr={data['m_eff']['daily_net_R']['mean_offdiag_corr']:.3f}), "
            f"weekly `net_R` = **{data['m_eff']['weekly_net_R']['m_eff']:.3f}**, "
            f"daily `net_pct` = **{data['m_eff']['daily_net_pct']['m_eff']:.3f}**, "
            f"weekly `net_pct` = **{data['m_eff']['weekly_net_pct']['m_eff']:.3f}**."
        ),
        "",
        "## 1. Standardized Hourly MTM Table (EW-3M Fixed Notional)",
        "",
        "| Strat | Tr | Net% | NetR | MTM R/DD | MDD% | Sh(1R/%) | W90dDD% | 22/23/24 R | AvgGross% | MaxLegs |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in data["standardized_mtm_table"]:
        yr = r["yr_mtm_R"]
        lines.append(
            f"| **{r['strategy']}** | {r['trades']} | {r['net_pct']:+.1f}% | {r['net_R']:+.2f} | "
            f"{r['mtm_R_over_DD']:.2f} | {r['mtm_max_dd_pct']:.1f}% | {r['daily_sharpe_1R']:.2f}/{r['daily_sharpe_pct']:.2f} | "
            f"{r['worst_90d_dd_pct']:.1f}% | {yr['2022']:+.1f}/{yr['2023']:+.1f}/{yr['2024']:+.1f} | "
            f"{r['avg_gross_exp_pct']:.1f}% | {r['max_concurrent_legs']} |"
        )
    ew = data["naive_ew7_diagnostic"]
    y7 = ew["yr_mtm_R"]
    lines.append(
        f"| **EW-7 (diag)** | — | {ew['net_pct']:+.1f}% | {ew['net_R']:+.2f} | {ew['mtm_R_over_DD']:.2f} | "
        f"{ew['mtm_max_dd_pct']:.1f}% | {ew['daily_sharpe_1R']:.2f}/{ew['daily_sharpe_pct']:.2f} | "
        f"{ew['worst_90d_dd_pct']:.1f}% | {y7['2022']:+.1f}/{y7['2023']:+.1f}/{y7['2024']:+.1f} | — | — |"
    )
    lines.extend([
        "",
        "## 2. Daily MTM `net_R` Correlation",
        "",
        _md_matrix(data["corr_daily_net_R"], STRATEGIES),
        "",
        "## 3. Weekly MTM `net_R` Correlation",
        "",
        _md_matrix(data["corr_weekly_net_R"], STRATEGIES),
        "",
        "## 4. Daily MTM `net_pct` Correlation",
        "",
        _md_matrix(data["corr_daily_net_pct"], STRATEGIES),
        "",
        "## 5. Active-Hour Jaccard Overlap",
        "",
        _md_matrix(data["active_hour_jaccard"], STRATEGIES),
        "",
        "## 6. Conditional Mean DD% of Column When Row is in Worst 10% DD Hours",
        "",
        _md_matrix(data["cond_dd_pct_when_row_in_worst_10pct"], STRATEGIES, fmt=".2f"),
        "",
    ])
    path.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    res = run_cross_wave_audit()
    print("=== M_EFF ===")
    for k, v in res["m_eff"].items():
        print(f"  {k}: m_eff={v['m_eff']:.3f}, avg_corr={v['mean_offdiag_corr']:.3f}")
    print("\n=== STANDARDIZED MTM TABLE ===")
    for r in res["standardized_mtm_table"]:
        yr = r["yr_mtm_R"]
        print(
            f"  {r['strategy']}: tr={r['trades']} net={r['net_pct']:+.1f}% R={r['net_R']:+.2f} "
            f"R/DD={r['mtm_R_over_DD']:.2f} MDD={r['mtm_max_dd_pct']:.1f}% Sh={r['daily_sharpe_1R']:.2f}/{r['daily_sharpe_pct']:.2f} "
            f"W90d={r['worst_90d_dd_pct']:.1f}% yrR=[{yr['2022']:+.1f},{yr['2023']:+.1f},{yr['2024']:+.1f}] "
            f"gross={r['avg_gross_exp_pct']:.1f}% maxL={r['max_concurrent_legs']}"
        )
    print(f"\n  EW7_DIAG: {res['naive_ew7_diagnostic']}")
    print("\n=== DAILY NET_R CORR ===")
    print(pd.DataFrame(res["corr_daily_net_R"]).to_string())
    print("\n=== WEEKLY NET_R CORR ===")
    print(pd.DataFrame(res["corr_weekly_net_R"]).to_string())
    print("\n=== JACCARD ===")
    print(pd.DataFrame(res["active_hour_jaccard"]).to_string())
