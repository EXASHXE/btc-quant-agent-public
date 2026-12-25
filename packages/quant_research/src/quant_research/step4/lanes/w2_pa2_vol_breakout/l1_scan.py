"""L1 Scan (0 L2 trials) for FAM-06 / W2-PA2-VOL-REGIME-BREAKOUT.

Tests 6 structurally novel vol-regime-transition breakout axes across:
- Symbols: BTCUSDT, ETHUSDT, SOLUSDT
- Bar frames: 1h, 4h
- Forward horizons: 12h, 24h, 72h, 168h, 336h (entry at k+1 open, exit at k+1+H open)
- Discovery eval period ONLY: 2022-01-01 .. 2024-12-31 (2021-12 warmup excluded from scoring)
- Reports both non-overlapping event stats (exact k+1 open + mark funding - 20bp RT) and
  all-bar HAC-adjusted stats, 2022/2023/2024 yearly stability, Long vs Short breakdown,
  and structural overlap against the closed Q40+Donchian reference baseline.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.lanes.common.eval_harness import FundingLedger
from quant_research.step4.lanes.w2_pa2_vol_breakout.data_loader import (
    EVAL_END_MS,
    EVAL_START_MS,
    EVIDENCE_DIR,
    SYMBOLS,
    load_discovery_symbol_bundle,
)
from quant_research.step4.lanes.w2_pa2_vol_breakout.features import (
    build_l1_axis_signals,
    compute_causal_features,
)

HORIZONS_H: tuple[int, ...] = (12, 24, 72, 168, 336)
BAR_FRAMES: tuple[int, ...] = (1, 4)
RT_COST_BP: float = 20.0  # 10 bp/side taker round-trip
YEARS: tuple[int, ...] = (2022, 2023, 2024)


def _newey_west_tstat(x: np.ndarray, max_lag: int) -> float:
    """Newey-West HAC t-statistic for the sample mean of x."""
    n = len(x)
    if n < 5:
        return 0.0
    mu = float(np.mean(x))
    u = x - mu
    gamma0 = float(np.dot(u, u)) / n
    lrv = gamma0
    lag_cap = min(max(1, int(max_lag)), n - 2)
    for lag in range(1, lag_cap + 1):
        w = 1.0 - lag / (lag_cap + 1.0)
        cov = float(np.dot(u[lag:], u[:-lag])) / n
        lrv += 2.0 * w * cov
    if lrv <= 0.0:
        return 0.0
    se = float(np.sqrt(lrv / n))
    return mu / se if se > 0.0 else 0.0


def _window_overlap_stats(sig: np.ndarray, ref: np.ndarray, half_win: int) -> dict[str, float]:
    """Compute same-bar correlation and +/- half_win event overlap vs closed Q40+Donchian."""
    s_nz = sig != 0
    r_nz = ref != 0
    n_s = int(s_nz.sum())
    n_r = int(r_nz.sum())
    corr = (
        float(np.corrcoef(sig.astype("float64"), ref.astype("float64"))[0, 1])
        if n_s > 0 and n_r > 0
        else 0.0
    )
    if not np.isfinite(corr):
        corr = 0.0
    # Dilate reference active mask by +/- half_win bars
    if n_r > 0 and n_s > 0:
        kernel = np.ones(2 * half_win + 1, dtype="int64")
        r_dil = np.convolve(r_nz.astype("int64"), kernel, mode="same") > 0
        near_overlap = float((s_nz & r_dil).sum() / n_s)
        exact_jaccard = float((s_nz & r_nz).sum() / max(1, (s_nz | r_nz).sum()))
    else:
        near_overlap = 0.0
        exact_jaccard = 0.0
    return {
        "corr_vs_q40_donch": round(corr, 4),
        "exact_jaccard_vs_q40_donch": round(exact_jaccard, 4),
        "near_12h_overlap_vs_q40_donch": round(near_overlap, 4),
    }


def _evaluate_axis_horizon(
    df: pd.DataFrame,
    sig: np.ndarray,
    ledger: FundingLedger,
    *,
    bar_hours: int,
    horizon_h: int,
) -> dict[str, Any]:
    """Evaluate one axis at one forward horizon using strict k+1 open entry physics."""
    h_bars = max(1, round(horizon_h / bar_hours))
    n = len(df)
    open_ms = df["open_ms"].to_numpy(dtype="int64")
    opens = df["open"].to_numpy(dtype="float64")
    years = df["year"].to_numpy(dtype="int32")
    dec_ms = df["decision_ms"].to_numpy(dtype="int64")

    # Eligible trigger bars: in eval window [2022-01, 2024-12], with k+1 and k+1+h_bars inside df.
    eval_mask = (dec_ms >= EVAL_START_MS) & (dec_ms < EVAL_END_MS)
    valid_idx = np.arange(n)
    max_k = n - 2 - h_bars
    if max_k <= 0:
        return {"n_events": 0}

    trig_mask = eval_mask & (valid_idx <= max_k) & (sig != 0)
    all_k = np.flatnonzero(trig_mask)
    if len(all_k) == 0:
        return {"n_events": 0, "n_raw_bars": 0}

    # 1) All-trigger gross price returns (k+1 open -> k+1+h_bars open)
    entry_k = all_k + 1
    exit_k = entry_k + h_bars
    sides_all = sig[all_k].astype("float64")
    gross_all_bp = sides_all * ((opens[exit_k] - opens[entry_k]) / opens[entry_k]) * 10_000.0
    hac_t = _newey_west_tstat(gross_all_bp, max_lag=h_bars)

    # 2) Non-overlapping events (cooldown = h_bars) with EXACT mark_klines funding & 20bp RT cost
    ev_k_list: list[int] = []
    next_allowed = -1
    for k in all_k:
        if int(k) >= next_allowed:
            ev_k_list.append(int(k))
            next_allowed = int(k) + h_bars

    ev_k = np.asarray(ev_k_list, dtype="int64")
    n_ev = len(ev_k)
    ev_sides = sig[ev_k].astype("int64")
    ev_gross_price_bp = np.empty(n_ev, dtype="float64")
    ev_fund_bp = np.empty(n_ev, dtype="float64")
    ev_years = np.empty(n_ev, dtype="int32")

    for i, k in enumerate(ev_k):
        e_idx = int(k) + 1
        x_idx = e_idx + h_bars
        epx = float(opens[e_idx])
        xpx = float(opens[x_idx])
        s = int(ev_sides[i])
        ev_gross_price_bp[i] = float(s) * ((xpx - epx) / epx) * 10_000.0
        f_pct, _, _ = ledger.cashflow(
            side=s,
            entry_ms=int(open_ms[e_idx]),
            exit_ms=int(open_ms[x_idx]),
            entry_price=epx,
            adverse_funding_mult=1.0,
        )
        ev_fund_bp[i] = f_pct * 10_000.0
        ev_years[i] = years[e_idx]

    ev_gross_bp = ev_gross_price_bp + ev_fund_bp
    ev_net_bp = ev_gross_bp - RT_COST_BP

    mean_gross = float(np.mean(ev_gross_bp))
    mean_net = float(np.mean(ev_net_bp))
    std_net = float(np.std(ev_net_bp, ddof=1)) if n_ev > 1 else 0.0
    t_ev_gross = float(mean_gross / (np.std(ev_gross_bp, ddof=1) / np.sqrt(n_ev))) if n_ev > 1 and np.std(ev_gross_bp, ddof=1) > 0 else 0.0
    t_ev_net = float(mean_net / (std_net / np.sqrt(n_ev))) if n_ev > 1 and std_net > 0 else 0.0

    by_year: dict[str, dict[str, float | int]] = {}
    yr_pos_count = 0
    for yr in YEARS:
        m = ev_years == yr
        cnt = int(m.sum())
        if cnt > 0:
            mg = float(np.mean(ev_gross_bp[m]))
            mn = float(np.mean(ev_net_bp[m]))
            if mn > 0.0:
                yr_pos_count += 1
        else:
            mg, mn = 0.0, 0.0
        by_year[str(yr)] = {"n": cnt, "gross_bp": round(mg, 2), "net_bp": round(mn, 2)}

    long_m = ev_sides == 1
    short_m = ev_sides == -1
    long_net = float(np.mean(ev_net_bp[long_m])) if long_m.any() else 0.0
    short_net = float(np.mean(ev_net_bp[short_m])) if short_m.any() else 0.0

    return {
        "n_raw_bars": len(all_k),
        "all_bar_gross_bp": round(float(np.mean(gross_all_bp)), 2),
        "all_bar_hac_t": round(float(hac_t), 3),
        "n_events": int(n_ev),
        "n_long": int(long_m.sum()),
        "n_short": int(short_m.sum()),
        "ev_gross_price_bp": round(float(np.mean(ev_gross_price_bp)), 2),
        "ev_fund_bp": round(float(np.mean(ev_fund_bp)), 2),
        "ev_gross_bp": round(mean_gross, 2),
        "ev_net_bp": round(mean_net, 2),
        "ev_t_gross": round(t_ev_gross, 3),
        "ev_t_net": round(t_ev_net, 3),
        "ev_win_rate": round(float(np.mean(ev_net_bp > 0.0)), 4),
        "long_net_bp": round(long_net, 2),
        "short_net_bp": round(short_net, 2),
        "years_net_pos": int(yr_pos_count),
        "by_year": by_year,
    }


def run_l1_scan(output_dir: Path | None = None) -> dict[str, Any]:
    """Execute full L1 scan across 6 axes x 2 timeframes x 3 symbols x 5 horizons."""
    out_dir = output_dir if output_dir is not None else EVIDENCE_DIR
    out_dir.mkdir(parents=True, exist_ok=True)

    data_audits: list[dict[str, Any]] = []
    detailed_rows: list[dict[str, Any]] = []
    overlap_summary: list[dict[str, Any]] = []

    for bar_hours in BAR_FRAMES:
        half_win_12h = max(1, round(12 / bar_hours))
        for symbol in SYMBOLS:
            panel, ledger, audit = load_discovery_symbol_bundle(symbol, bar_hours=bar_hours)
            data_audits.append(audit)
            feat = compute_causal_features(panel, bar_hours=bar_hours)
            axis_sigs = build_l1_axis_signals(feat)

            eval_mask = (feat["decision_ms"].to_numpy(dtype="int64") >= EVAL_START_MS) & (
                feat["decision_ms"].to_numpy(dtype="int64") < EVAL_END_MS
            )
            ref_eval = feat["ref_closed_q40_donchian"].to_numpy(dtype="int8")[eval_mask]

            for axis_name, sig in axis_sigs.items():
                ov = _window_overlap_stats(sig[eval_mask], ref_eval, half_win=half_win_12h)
                overlap_summary.append(
                    {
                        "frame": f"{bar_hours}h",
                        "symbol": symbol,
                        "axis": axis_name,
                        **ov,
                    }
                )
                for h in HORIZONS_H:
                    res = _evaluate_axis_horizon(
                        feat, sig, ledger, bar_hours=bar_hours, horizon_h=h
                    )
                    detailed_rows.append(
                        {
                            "frame": f"{bar_hours}h",
                            "symbol": symbol,
                            "axis": axis_name,
                            "horizon_h": h,
                            **res,
                        }
                    )

    # Pooled cross-symbol summary by (frame, axis, horizon_h)
    pooled_summary: list[dict[str, Any]] = []
    df_det = pd.DataFrame(detailed_rows)
    for (frame, axis_name, h), grp in df_det.groupby(["frame", "axis", "horizon_h"], sort=True):
        total_ev = int(grp["n_events"].sum())
        if total_ev == 0:
            continue
        w = grp["n_events"].to_numpy(dtype="float64")
        wt_gross = float(np.sum(w * grp["ev_gross_bp"].to_numpy(dtype="float64")) / total_ev)
        wt_net = float(np.sum(w * grp["ev_net_bp"].to_numpy(dtype="float64")) / total_ev)
        wt_fund = float(np.sum(w * grp["ev_fund_bp"].to_numpy(dtype="float64")) / total_ev)
        # Equal-weight across BTC/ETH/SOL
        eq_gross = float(grp["ev_gross_bp"].mean())
        eq_net = float(grp["ev_net_bp"].mean())
        mean_t_net = float(grp["ev_t_net"].mean())
        mean_hac_t = float(grp["all_bar_hac_t"].mean())
        sym_pos = int((grp["ev_net_bp"] > 0.0).sum())

        # Pooled yearly net bp across all 3 symbols (event-weighted)
        yr_net: dict[str, float] = {}
        yr_n: dict[str, int] = {}
        yr_pos = 0
        for yr in YEARS:
            yk = str(yr)
            num, den = 0.0, 0
            for by in grp["by_year"]:
                if isinstance(by, dict) and yk in by:
                    cnt = int(by[yk]["n"])
                    num += cnt * float(by[yk]["net_bp"])
                    den += cnt
            val = num / den if den > 0 else 0.0
            yr_net[yk] = round(val, 2)
            yr_n[yk] = den
            if val > 0.0:
                yr_pos += 1

        pooled_summary.append(
            {
                "frame": frame,
                "axis": axis_name,
                "horizon_h": int(h),
                "total_events": total_ev,
                "wt_gross_bp": round(wt_gross, 2),
                "wt_fund_bp": round(wt_fund, 2),
                "wt_net_bp": round(wt_net, 2),
                "eq_gross_bp": round(eq_gross, 2),
                "eq_net_bp": round(eq_net, 2),
                "mean_t_net": round(mean_t_net, 3),
                "mean_hac_t": round(mean_hac_t, 3),
                "syms_net_pos": sym_pos,
                "years_net_pos": yr_pos,
                "yr_net_bp": yr_net,
                "yr_events": yr_n,
                "long_net_bp_eq": round(float(grp["long_net_bp"].mean()), 2),
                "short_net_bp_eq": round(float(grp["short_net_bp"].mean()), 2),
            }
        )

    pooled_summary.sort(key=lambda r: (r["years_net_pos"], r["wt_net_bp"]), reverse=True)

    payload = {
        "lane": "FAM-06 / W2-PA2-VOL-REGIME-BREAKOUT",
        "tier": "discovery",
        "eval_window_utc": "2022-01-01T00:00:00Z .. 2024-12-31T23:59:59Z",
        "rt_cost_bp_hurdle": RT_COST_BP,
        "data_audits": data_audits,
        "overlap_vs_closed_q40_donchian": overlap_summary,
        "pooled_summary": pooled_summary,
        "detailed": detailed_rows,
    }
    out_json = out_dir / "l1_scan_results.json"
    out_json.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def _print_summary(payload: dict[str, Any]) -> None:
    print("=== L1 SCAN POOLED SUMMARY (Top 25 by years_net_pos, wt_net_bp) ===")
    hdr = (
        f"{'Frame':<5} {'Axis':<18} {'H':>4} {'Ev':>5} {'Gross':>7} {'Fund':>6} {'Net':>7} "
        f"{'tNet':>6} {'HACt':>6} {'Sym+':>4} {'Yr+':>3} {'2022':>7} {'2023':>7} {'2024':>7} "
        f"{'L_bp':>7} {'S_bp':>7}"
    )
    print(hdr)
    print("-" * len(hdr))
    for r in payload["pooled_summary"][:25]:
        yn = r["yr_net_bp"]
        print(
            f"{r['frame']:<5} {r['axis']:<18} {r['horizon_h']:>4} {r['total_events']:>5} "
            f"{r['wt_gross_bp']:>7.1f} {r['wt_fund_bp']:>6.1f} {r['wt_net_bp']:>7.1f} "
            f"{r['mean_t_net']:>6.2f} {r['mean_hac_t']:>6.2f} {r['syms_net_pos']:>4} "
            f"{r['years_net_pos']:>3} {yn['2022']:>7.1f} {yn['2023']:>7.1f} {yn['2024']:>7.1f} "
            f"{r['long_net_bp_eq']:>7.1f} {r['short_net_bp_eq']:>7.1f}"
        )
    print("\n=== BOTTOM 10 (check strong negative/fade regimes) ===")
    for r in payload["pooled_summary"][-10:]:
        yn = r["yr_net_bp"]
        print(
            f"{r['frame']:<5} {r['axis']:<18} {r['horizon_h']:>4} {r['total_events']:>5} "
            f"{r['wt_gross_bp']:>7.1f} {r['wt_fund_bp']:>6.1f} {r['wt_net_bp']:>7.1f} "
            f"{r['mean_t_net']:>6.2f} {r['mean_hac_t']:>6.2f} {r['syms_net_pos']:>4} "
            f"{r['years_net_pos']:>3} {yn['2022']:>7.1f} {yn['2023']:>7.1f} {yn['2024']:>7.1f} "
            f"{r['long_net_bp_eq']:>7.1f} {r['short_net_bp_eq']:>7.1f}"
        )
    print("\n=== OVERLAP VS CLOSED Q40+DONCHIAN (mean across symbols) ===")
    df_ov = pd.DataFrame(payload["overlap_vs_closed_q40_donchian"])
    print(df_ov.groupby(["frame", "axis"])[["corr_vs_q40_donch", "exact_jaccard_vs_q40_donch", "near_12h_overlap_vs_q40_donch"]].mean().round(4))


if __name__ == "__main__":
    res = run_l1_scan()
    _print_summary(res)
