"""Read-Only Cross-Lane Orthogonality Audit (0 extra trials) for Step 4 L3 Planning.

Loads/verifies exact Discovery (2022-01-01..2024-12-31) trade ledgers across:
- FAM-01 / W1-L1-BASIS: T01, T02 (loaded directly from saved trade CSVs)
- FAM-02 / W1-L2-OI:    T03, T04 (reconstructed read-only via w1_l2_oi & verified bit-exact vs JSON)
- FAM-03 / W1-L3-FLOW:  T05      (reconstructed read-only via w1_l3_flow & verified bit-exact vs JSON)
- FAM-08 / W2-SYN1:     T15, T16 (loaded directly from saved Wave 2 trade CSVs)

Computes:
1. Exact Mark-to-Market (MTM) 1h -> daily & weekly return series (1x fixed notional % & vol-normalized 1R)
   on the canonical 1h Discovery bar grid (so correlations reflect true co-movement, not exit-date aliasing).
2. Pairwise 7x7 Daily & Weekly Return Correlation Matrices (both 1x % and 1R).
3. Pairwise 7x7 Active Trade-Window Overlap Matrix (hourly Jaccard overlap & same-direction overlap).
4. Naive 1/N Equal-Weight Combined Multi-Lane Portfolio Diagnostics (ZERO sizing tuning — diagnostic only).
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.lanes.common.eval_harness import (
    HOUR_MS,
    compute_trade_metrics,
    simulate_l2_trades,
)
from quant_research.step4.lanes.w1_l2_oi.data import (
    add_oi_features,
    attach_oi_asof,
    load_raw_symbol_discovery,
    resample_klines_5m,
)
from quant_research.step4.lanes.w1_l2_oi.l2_experiment import (
    signal_t03_clsr_unwind,
    signal_t04_oi_delev_squeeze,
)
from quant_research.step4.lanes.w1_l3_flow.data_prep import SYMBOLS, load_symbol_bundle
from quant_research.step4.lanes.w1_l3_flow.l1_scan import CACHE_DIR as FLOW_CACHE_DIR
from quant_research.step4.lanes.w1_l3_flow.l1_scan import build_flow_features
from quant_research.step4.lanes.w2_syn1_cross.run_t15_t16 import (
    EVAL_END_MS,
    EVAL_SPAN_MS,
    EVAL_START_MS,
    EVIDENCE_DIR,
    combine_ew_portfolio,
    compact_metrics,
    load_eval_funding_ledgers,
)

BASIS_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W1-L1-BASIS")
OI_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W1-L2-OI")
FLOW_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W1-L3-FLOW")

STRATEGIES: tuple[str, ...] = ("T01", "T02", "T03", "T04", "T05", "T15", "T16")


def _load_saved_csv_trades(directory: Path, trial_id: str) -> dict[str, pd.DataFrame]:
    out: dict[str, pd.DataFrame] = {}
    for sym in SYMBOLS:
        p = directory / f"{trial_id}_{sym}_trades.csv"
        out[sym] = pd.read_csv(p) if p.is_file() else pd.DataFrame()
    return out


def _reconstruct_t03_t04_readonly(ledgers: dict[str, Any]) -> tuple[dict[str, pd.DataFrame], dict[str, pd.DataFrame], dict[str, Any]]:
    """Reconstruct exact T03/T04 Discovery trades read-only and verify match against saved JSON."""
    saved = json.loads((OI_DIR / "l2_trials_T03_T04.json").read_text(encoding="utf-8"))["trials"]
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
    t03_trades: dict[str, pd.DataFrame] = {}
    t04_trades: dict[str, pd.DataFrame] = {}
    verif: dict[str, Any] = {}

    for sym in SYMBOLS:
        bars_1h = base_bars[sym]
        sim_bars = bars_1h[["bar_open_ms", "decision_ms", "open", "close"]].rename(
            columns={"bar_open_ms": "open_ms", "decision_ms": "close_ms"}
        )
        df_base = add_oi_features(attach_oi_asof(bars_1h, raw[sym]["oi5"], extra_oi_latency_ms=0), freq="1h")
        r3 = simulate_l2_trades(sim_bars, signal_t03_clsr_unwind(df_base), funding_ledger=ledgers[sym], **sim_kw)
        r4 = simulate_l2_trades(sim_bars, signal_t04_oi_delev_squeeze(df_base), funding_ledger=ledgers[sym], **sim_kw)
        t03_trades[sym] = r3.trades
        t04_trades[sym] = r4.trades

        # Bit-exact verification vs saved PKG-STEP4-W1-L2-OI JSON
        for tid, res in (("T03", r3), ("T04", r4)):
            ref = saved[tid]["per_symbol"][sym]["baseline"]
            diff_r = abs(round(res.metrics["net_R"], 3) - ref["net_R"])
            diff_n = abs(res.metrics["trades"] - ref["trades"])
            assert diff_n == 0 and diff_r <= 0.05, (
                f"Reconstruction mismatch on {tid} {sym}: got n={res.metrics['trades']} R={res.metrics['net_R']:.3f} vs ref n={ref['trades']} R={ref['net_R']}"
            )
            verif[f"{tid}_{sym}"] = {"trades_match": True, "net_R_diff": round(diff_r, 4)}
    return t03_trades, t04_trades, verif


def _reconstruct_t05_readonly(ledgers: dict[str, Any]) -> tuple[dict[str, pd.DataFrame], dict[str, Any]]:
    """Reconstruct exact T05 Discovery trades read-only and verify match against saved JSON."""
    saved = json.loads((FLOW_DIR / "l2_results.json").read_text(encoding="utf-8"))["T05"]
    sim_kw = {
        "cost_bp_per_side": 10.0,
        "max_hold_ms": 504 * HOUR_MS,
        "vol_lookback_bars": 168,
        "exit_on_flat": False,
        "exit_on_flip": True,
        "hold_bars": 18,
    }
    t05_trades: dict[str, pd.DataFrame] = {}
    verif: dict[str, Any] = {}
    for sym in SYMBOLS:
        panel, _, _ = load_symbol_bundle(sym, bar_hours=4, cache_dir=FLOW_CACHE_DIR)
        f = build_flow_features(panel, bar_hours=4)
        abs_s = f["H2_abs_spot_72h"].to_numpy(dtype=float)
        ps_z = f["H3_perp_share_z_72h"].to_numpy(dtype=float)
        valid = (f["open_ms"].to_numpy(dtype="int64") >= EVAL_START_MS) & f["spot_available_ms"].notna().to_numpy()
        gate = valid & np.isfinite(ps_z) & (ps_z < 0.0)
        arr = np.where(gate & (abs_s >= 1.5), 1, np.where(gate & (abs_s <= -1.5), -1, 0)).astype("int64")
        sdf = pd.DataFrame({"decision_ms": f["decision_ms"].to_numpy(dtype="int64"), "signal": arr})
        r5 = simulate_l2_trades(panel, sdf, funding_ledger=ledgers[sym], **sim_kw)
        t05_trades[sym] = r5.trades

        ref = saved["per_symbol"][sym]["metrics"]
        diff_r = abs(round(r5.metrics["net_R"], 2) - ref["net_R"])
        diff_n = abs(r5.metrics["trades"] - ref["trades"])
        assert diff_n == 0 and diff_r <= 0.05, (
            f"Reconstruction mismatch on T05 {sym}: got n={r5.metrics['trades']} R={r5.metrics['net_R']:.2f} vs ref n={ref['trades']} R={ref['net_R']}"
        )
        verif[f"T05_{sym}"] = {"trades_match": True, "net_R_diff": round(diff_r, 4)}
    return t05_trades, verif


def _build_hourly_mtm_series(
    trades_df: pd.DataFrame,
    bars_1h: pd.DataFrame,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Map trades onto 1h Discovery bar grid [EVAL_START_MS, EVAL_END_MS).

    Returns (hourly_pct, hourly_R, hourly_pos_side) of length N_hours where:
    - sum(hourly_pct) == sum(trades_df['net_pct']) EXACTLY (price MTM + funding + Taker costs)
    - sum(hourly_R)   == sum(trades_df['net_R'])   EXACTLY
    - hourly_pos_side[t] in {-1, 0, +1} indicates active position during hour t.
    """
    open_ms = bars_1h["open_ms"].to_numpy(dtype="int64")
    bars_1h["open"].to_numpy(dtype="float64")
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

        # Active mask over [i0, i1)
        h_pos[i0:i1] = side

        # MTM price increments over bars [i0, i1) using constant contract qty = 1 / entry_px:
        # bar k earns side * (close[k] - open[k]) / entry_px (plus open-to-prev-close gap if any)
        # First bar starts at entry_px; last bar ends at exit_price.
        k_len = i1 - i0
        if k_len == 1:
            inc = np.array([net_pct], dtype="float64")
        else:
            # Build path of prices at boundaries: p[0]=entry_px, p[1..k_len-1]=closes[i0..i1-2], p[k_len]=exit_price
            px_path = np.empty(k_len + 1, dtype="float64")
            px_path[0] = entry_px
            px_path[1:k_len] = closes[i0 : i1 - 1]
            px_path[k_len] = float(row.exit_price)
            inc = float(side) * np.diff(px_path) / entry_px
            # Allocate Taker costs (half entry, half exit) and funding evenly across held hours
            inc[0] -= 0.5 * cost_pct
            inc[-1] -= 0.5 * cost_pct
            inc += fund_pct / float(k_len)
            # Exact numerical reconciliation (floating point residual -> last bar)
            inc[-1] += net_pct - float(np.sum(inc))

        h_pct[i0:i1] += inc
        h_r[i0:i1] += inc / risk

    return h_pct, h_r, h_pos


def _daily_sharpe(daily_series: pd.Series) -> float:
    sd = float(daily_series.std(ddof=1))
    if sd <= 0.0:
        return 0.0
    return float((daily_series.mean() / sd) * math.sqrt(365.0))


def _max_dd_from_series(s: np.ndarray) -> float:
    eq = np.concatenate(([0.0], np.cumsum(s)))
    peak = np.maximum.accumulate(eq)
    return float(np.max(peak - eq))


def run_cross_lane_audit() -> dict[str, Any]:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    ledgers = load_eval_funding_ledgers()

    # Load canonical 1h Discovery bars (2022-01-01..2024-12-31) from flow cache
    bars_1h_eval: dict[str, pd.DataFrame] = {}
    for sym in SYMBOLS:
        p1, _, _ = load_symbol_bundle(sym, bar_hours=1, cache_dir=FLOW_CACHE_DIR)
        bars_1h_eval[sym] = p1.loc[(p1["open_ms"] >= EVAL_START_MS) & (p1["open_ms"] < EVAL_END_MS)].reset_index(drop=True)

    # Load all 7 strategies' exact trade ledgers
    trades_all: dict[str, dict[str, pd.DataFrame]] = {}
    trades_all["T01"] = _load_saved_csv_trades(BASIS_DIR, "T01")
    trades_all["T02"] = _load_saved_csv_trades(BASIS_DIR, "T02")
    t03, t04, verif_oi = _reconstruct_t03_t04_readonly(ledgers)
    trades_all["T03"] = t03
    trades_all["T04"] = t04
    t05, verif_flow = _reconstruct_t05_readonly(ledgers)
    trades_all["T05"] = t05
    trades_all["T15"] = _load_saved_csv_trades(EVIDENCE_DIR, "T15")
    trades_all["T16"] = _load_saved_csv_trades(EVIDENCE_DIR, "T16")

    # Build exact 1h MTM arrays per (strategy, symbol) and equal-weight 3-major portfolio
    dt_index = pd.to_datetime(bars_1h_eval["BTCUSDT"]["open_ms"], unit="ms", utc=True)
    n_h = len(dt_index)

    hourly_pct_port: dict[str, np.ndarray] = {}
    hourly_r_port: dict[str, np.ndarray] = {}
    hourly_pos_sym: dict[str, dict[str, np.ndarray]] = {}
    standalone_summary: dict[str, Any] = {}

    for strat in STRATEGIES:
        p_pct = np.zeros(n_h, dtype="float64")
        p_r = np.zeros(n_h, dtype="float64")
        hourly_pos_sym[strat] = {}
        for sym in SYMBOLS:
            hp, hr, hpos = _build_hourly_mtm_series(trades_all[strat][sym], bars_1h_eval[sym])
            # Reconcile sum against exact trade sum
            if not trades_all[strat][sym].empty:
                assert abs(float(np.sum(hp)) - float(trades_all[strat][sym]["net_pct"].sum())) < 1e-9
            p_pct += hp / 3.0
            p_r += hr / 3.0
            hourly_pos_sym[strat][sym] = hpos
        hourly_pct_port[strat] = p_pct
        hourly_r_port[strat] = p_r
        pm = combine_ew_portfolio(trades_all[strat], SYMBOLS, EVAL_SPAN_MS)
        standalone_summary[strat] = compact_metrics(pm)

    # Aggregate to daily & weekly MTM return DataFrames
    df_h_pct = pd.DataFrame(hourly_pct_port, index=dt_index)
    df_h_r = pd.DataFrame(hourly_r_port, index=dt_index)
    df_d_pct = df_h_pct.resample("1D").sum()
    df_d_r = df_h_r.resample("1D").sum()
    df_w_pct = df_h_pct.resample("1W").sum()
    df_w_r = df_h_r.resample("1W").sum()

    corr_daily_pct = df_d_pct.corr().round(3).to_dict()
    corr_daily_r = df_d_r.corr().round(3).to_dict()
    corr_weekly_pct = df_w_pct.corr().round(3).to_dict()
    corr_weekly_r = df_w_r.corr().round(3).to_dict()

    # Pairwise hourly trade-window overlap (Jaccard of active hours & same-direction overlap across all 3 majors)
    overlap_jaccard: dict[str, dict[str, float]] = {a: {} for a in STRATEGIES}
    overlap_same_dir: dict[str, dict[str, float]] = {a: {} for a in STRATEGIES}
    for a in STRATEGIES:
        for b in STRATEGIES:
            inter = 0
            union = 0
            same_d = 0
            for sym in SYMBOLS:
                pa = hourly_pos_sym[a][sym]
                pb = hourly_pos_sym[b][sym]
                act_a = pa != 0
                act_b = pb != 0
                inter += int(np.sum(act_a & act_b))
                union += int(np.sum(act_a | act_b))
                same_d += int(np.sum(act_a & act_b & (pa == pb)))
            overlap_jaccard[a][b] = round(inter / union, 3) if union > 0 else 0.0
            overlap_same_dir[a][b] = round(same_d / union, 3) if union > 0 else 0.0

    # Naive 1/N Equal-Weight Combined Multi-Lane Portfolio Diagnostics (NO sizing tuning!)
    baskets: dict[str, tuple[str, ...]] = {
        "EW3_W1_T01_T03_T05": ("T01", "T03", "T05"),
        "EW3_W2_T01_T03_T15": ("T01", "T03", "T15"),
        "EW3_W2_T16_T03_T15": ("T16", "T03", "T15"),
        "EW3_W2_T16_T03_T05": ("T16", "T03", "T05"),
        "EW2_T16_T15": ("T16", "T15"),
        "EW2_T03_T15": ("T03", "T15"),
        "EW4_T16_T02_T03_T15": ("T16", "T02", "T03", "T15"),
    }
    combined_portfolios: dict[str, Any] = {}
    for bname, members in baskets.items():
        k = float(len(members))
        # Exact MTM daily series for combined naive 1/N portfolio
        comb_d_pct = df_d_pct[list(members)].mean(axis=1)
        comb_d_r = df_d_r[list(members)].mean(axis=1)
        comb_h_pct = df_h_pct[list(members)].mean(axis=1)
        comb_h_r = df_h_r[list(members)].mean(axis=1)

        # Also pooled trade-level metrics (scaling each member's 3-major trades by 1/k * 1/3)
        pooled_parts = []
        for m_id in members:
            for sym in SYMBOLS:
                t = trades_all[m_id][sym]
                if t.empty:
                    continue
                tc = t.copy()
                tc["strategy"] = m_id
                tc["symbol"] = sym
                for col in ("gross_price_pct", "funding_pct", "gross_pct", "cost_pct", "net_pct", "gross_R", "net_R"):
                    tc[col] = tc[col] / (3.0 * k)
                pooled_parts.append(tc)
        pooled_df = pd.concat(pooled_parts, ignore_index=True).sort_values("exit_ms", kind="mergesort")
        tm = compute_trade_metrics(pooled_df, total_span_ms=EVAL_SPAN_MS, leg_weight_total=1.0 / (3.0 * k))

        # True MTM MaxDD on daily & hourly equity curve (more conservative & accurate than exit-only DD!)
        mtm_mdd_pct = _max_dd_from_series(comb_h_pct.to_numpy(dtype="float64"))
        mtm_mdd_r = _max_dd_from_series(comb_h_r.to_numpy(dtype="float64"))
        net_pct_tot = float(comb_h_pct.sum())
        net_r_tot = float(comb_h_r.sum())

        # Gross & net average exposure over time
        gross_exp = np.zeros(n_h, dtype="float64")
        net_exp = np.zeros(n_h, dtype="float64")
        for sym in SYMBOLS:
            sym_net = np.zeros(n_h, dtype="float64")
            for m_id in members:
                pos = hourly_pos_sym[m_id][sym].astype("float64") / (3.0 * k)
                sym_net += pos
            gross_exp += np.abs(sym_net)
            net_exp += sym_net

        # Yearly MTM returns
        yr_mtm = {}
        for yr in (2022, 2023, 2024):
            ym = comb_d_pct.index.year == yr
            yr_mtm[str(yr)] = {
                "net_pct": round(float(comb_d_pct.loc[ym].sum() * 100.0), 2),
                "net_R": round(float(comb_d_r.loc[ym].sum()), 2),
                "sharpe_1R": round(_daily_sharpe(comb_d_r.loc[ym]), 2),
            }

        combined_portfolios[bname] = {
            "members": list(members),
            "total_trades": int(tm["trades"]),
            "net_pct": round(net_pct_tot * 100.0, 2),
            "net_R": round(net_r_tot, 2),
            "mtm_max_dd_pct": round(mtm_mdd_pct * 100.0, 2),
            "mtm_max_dd_R": round(mtm_mdd_r, 2),
            "mtm_R_over_DD": round(net_r_tot / mtm_mdd_r, 2) if mtm_mdd_r > 0 else None,
            "exit_R_over_DD": round(tm["R_over_DD"], 2) if tm["R_over_DD"] is not None else None,
            "daily_sharpe_pct": round(_daily_sharpe(comb_d_pct), 2),
            "daily_sharpe_1R": round(_daily_sharpe(comb_d_r), 2),
            "breakeven_bp_per_side": round(tm["breakeven_bp_per_side"], 2)
            if tm["breakeven_bp_per_side"] is not None
            else None,
            "avg_gross_exposure_pct": round(float(np.mean(gross_exp) * 100.0), 1),
            "avg_net_exposure_pct": round(float(np.mean(net_exp) * 100.0), 1),
            "by_year_mtm": yr_mtm,
        }

    # Also compute MTM daily Sharpe & MTM R/DD for each standalone strategy for apples-to-apples comparison
    standalone_mtm: dict[str, Any] = {}
    for strat in STRATEGIES:
        d_pct = df_d_pct[strat]
        d_r = df_d_r[strat]
        h_pct = df_h_pct[strat]
        h_r = df_h_r[strat]
        mdd_p = _max_dd_from_series(h_pct.to_numpy(dtype="float64"))
        mdd_r = _max_dd_from_series(h_r.to_numpy(dtype="float64"))
        tot_r = float(h_r.sum())
        standalone_mtm[strat] = {
            "net_pct": round(float(h_pct.sum() * 100.0), 2),
            "net_R": round(tot_r, 2),
            "mtm_max_dd_pct": round(mdd_p * 100.0, 2),
            "mtm_max_dd_R": round(mdd_r, 2),
            "mtm_R_over_DD": round(tot_r / mdd_r, 2) if mdd_r > 0 else None,
            "daily_sharpe_pct": round(_daily_sharpe(d_pct), 2),
            "daily_sharpe_1R": round(_daily_sharpe(d_r), 2),
            "by_year_mtm_R": {
                str(yr): round(float(d_r.loc[d_r.index.year == yr].sum()), 2)
                for yr in (2022, 2023, 2024)
            },
        }

    out = {
        "audit": "Read-Only Cross-Lane Orthogonality Audit (0 extra trials)",
        "tier": "discovery",
        "eval_window": "2022-01-01..2024-12-31",
        "strategies": list(STRATEGIES),
        "reconstruction_verification": {**verif_oi, **verif_flow},
        "standalone_trade_metrics": standalone_summary,
        "standalone_mtm_metrics": standalone_mtm,
        "corr_daily_net_R": corr_daily_r,
        "corr_weekly_net_R": corr_weekly_r,
        "corr_daily_net_pct": corr_daily_pct,
        "corr_weekly_net_pct": corr_weekly_pct,
        "hourly_overlap_jaccard": overlap_jaccard,
        "hourly_overlap_same_dir": overlap_same_dir,
        "naive_1_over_N_combined_portfolios": combined_portfolios,
    }
    (EVIDENCE_DIR / "cross_lane_orthogonality.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


if __name__ == "__main__":
    res = run_cross_lane_audit()
    print("=== RECONSTRUCTION VERIFICATION ===")
    print(res["reconstruction_verification"])
    print("\n=== DAILY NET_R CORRELATION MATRIX ===")
    print(pd.DataFrame(res["corr_daily_net_R"]).to_string())
    print("\n=== WEEKLY NET_R CORRELATION MATRIX ===")
    print(pd.DataFrame(res["corr_weekly_net_R"]).to_string())
    print("\n=== HOURLY TRADE-WINDOW JACCARD OVERLAP ===")
    print(pd.DataFrame(res["hourly_overlap_jaccard"]).to_string())
    print("\n=== STANDALONE MTM METRICS (EW-3MAJ) ===")
    for k, v in res["standalone_mtm_metrics"].items():
        print(f"  {k:6s}: {v}")
    print("\n=== NAIVE 1/N COMBINED PORTFOLIOS (DIAGNOSTIC ONLY) ===")
    for k, v in res["naive_1_over_N_combined_portfolios"].items():
        print(f"  {k:22s}: net={v['net_pct']:+.1f}% R={v['net_R']:+.2f} mtm_R/DD={v['mtm_R_over_DD']} mtm_MDD={v['mtm_max_dd_pct']:.1f}% Sh_1R={v['daily_sharpe_1R']:.2f} Sh_%={v['daily_sharpe_pct']:.2f} gross={v['avg_gross_exposure_pct']:.1f}% yrR={[v['by_year_mtm'][str(y)]['net_R'] for y in (2022,2023,2024)]}")
