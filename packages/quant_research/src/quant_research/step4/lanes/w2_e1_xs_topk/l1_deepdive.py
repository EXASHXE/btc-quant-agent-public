"""L1 Deep-Dive Mechanism & Dynamic-vs-Static Diagnostic (0 L2 trials) for W2-E1-XS-TOPK.

Audits:
1. Dynamic timing vs static coin-selection bias (circular shift null on weight matrices).
2. Ex-majors (21 altcoins only, removing BTC/ETH/SOL) durability.
3. Dynamic abstention (thresholded Top-K + CASH) & hysteresis (keep Top-K_keep, enter Top-K)
   to slash turnover without peeking.
4. Cross-sectional correlation to Wave 1 T05 (Spot Absorption) & T03 (CLSR Unwind) concepts.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import numpy as np
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.lanes.w2_e1_xs_topk.l1_scan import (
    BAR_HOURS,
    COST_BP_PER_SIDE,
    EVAL_START_MS,
    build_all_xs_signals,
    compute_pit_forward_returns,
    load_panel_matrices,
)
from quant_research.step4.lanes.w2_e1_xs_topk.panel_builder import EVIDENCE_DIR

DEEPDIVE_JSON_PATH: Path = EVIDENCE_DIR / "l1_deepdive.json"


def _eval_config(
    score_mat: np.ndarray,
    fwd_price: np.ndarray,
    fwd_fund: np.ndarray,
    years: np.ndarray,
    majors_mask: np.ndarray,
    *,
    t0: int,
    t1: int,
    hh: int,
    mode: str = "L2S2",
    thresh: float | None = None,
    ex_majors: bool = False,
    hysteresis_k: int | None = None,
    n_perm: int = 300,
) -> dict[str, Any]:
    h_bars = hh // BAR_HOURS
    sc = score_mat[t0:t1].copy()
    if ex_majors:
        sc[:, majors_mask] = np.nan
    pr = fwd_price[t0:t1]
    fn = fwd_fund[t0:t1]
    idxs = np.arange(0, t1 - t0, h_bars, dtype="int64")
    n_reb = len(idxs)
    n_sym = sc.shape[1]
    w_seq = np.zeros((n_reb, n_sym), dtype="float64")
    prev_long: set[int] = set()
    prev_short: set[int] = set()

    for i, k in enumerate(idxs):
        row = sc[int(k)]
        v = np.flatnonzero(np.isfinite(row))
        if len(v) < 6:
            prev_long, prev_short = set(), set()
            continue
        order = v[np.argsort(row[v], kind="mergesort")]
        w = np.zeros(n_sym, dtype="float64")
        if mode == "L2S2":
            if hysteresis_k is not None:
                top_keep = set(order[-hysteresis_k:].tolist())
                bot_keep = set(order[:hysteresis_k].tolist())
                longs = [c for c in prev_long if c in top_keep]
                for c in reversed(order.tolist()):
                    if len(longs) >= 2:
                        break
                    if c not in longs:
                        longs.append(c)
                shorts = [c for c in prev_short if c in bot_keep and c not in longs]
                for c in order.tolist():
                    if len(shorts) >= 2:
                        break
                    if c not in shorts and c not in longs:
                        shorts.append(c)
            else:
                longs = order[-2:].tolist()
                shorts = order[:2].tolist()
            if thresh is not None:
                longs = [c for c in longs if row[c] >= thresh]
                shorts = [c for c in shorts if row[c] <= -thresh]
            if longs:
                for c in longs:
                    w[c] = 0.5 / len(longs)
            if shorts:
                for c in shorts:
                    w[c] = -0.5 / len(shorts)
            prev_long, prev_short = set(longs), set(shorts)
        elif mode == "L2_THRESH":
            longs = [c for c in order[-2:].tolist() if (thresh is None or row[c] >= thresh)]
            if longs:
                for c in longs:
                    w[c] = 1.0 / len(longs)
        elif mode == "S2_THRESH":
            shorts = [c for c in order[:2].tolist() if (thresh is None or row[c] <= -thresh)]
            if shorts:
                for c in shorts:
                    w[c] = -1.0 / len(shorts)
        w_seq[i] = w

    pr_sub = np.where(np.isfinite(pr[idxs]), pr[idxs], 0.0)
    fn_sub = np.where(np.isfinite(fn[idxs]), fn[idxs], 0.0)
    tot_r = pr_sub + fn_sub
    cost_rate = COST_BP_PER_SIDE / 10_000.0

    def _eval_w(w_mat: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        turn_arr = np.concatenate(
            ([np.sum(np.abs(w_mat[0]))], np.sum(np.abs(np.diff(w_mat, axis=0)), axis=1))
        )
        gross = np.sum(w_mat * tot_r, axis=1)
        net = gross - turn_arr * cost_rate
        return net, gross, turn_arr

    net, gross, turn_arr = _eval_w(w_seq)
    obs = float(np.sum(net))

    # Circular shift null: preserves static coin bias AND autocorrelation, tests genuine timing!
    rng = np.random.default_rng(42)
    null_circ = np.empty(n_perm, dtype="float64")
    lo_s = max(2, n_reb // 10)
    hi_s = max(lo_s + 1, n_reb - lo_s)
    for p in range(n_perm):
        sh = int(rng.integers(lo_s, hi_s))
        n_p, _, _ = _eval_w(np.roll(w_seq, sh, axis=0))
        null_circ[p] = float(np.sum(n_p))
    p_circ = float((1 + int(np.sum(null_circ >= obs))) / (1 + n_perm))
    z_circ = float((obs - np.mean(null_circ)) / np.std(null_circ, ddof=1)) if np.std(null_circ, ddof=1) > 0 else 0.0

    # Cross-sectional symbol-label permutation null: destroys static coin identity, tests cross-sectional ranking!
    null_xs = np.empty(n_perm, dtype="float64")
    for p in range(n_perm):
        perm_cols = rng.permutation(n_sym)
        n_p, _, _ = _eval_w(w_seq[:, perm_cols])
        null_xs[p] = float(np.sum(n_p))
    p_xs = float((1 + int(np.sum(null_xs >= obs))) / (1 + n_perm))

    yr_sub = years[idxs]
    y22 = float(np.sum(net[yr_sub == 2022]) * 100.0)
    y23 = float(np.sum(net[yr_sub == 2023]) * 100.0)
    y24 = float(np.sum(net[yr_sub == 2024]) * 100.0)
    sd = float(np.std(net, ddof=1)) if n_reb > 1 else 0.0
    t_net = float(np.mean(net) / (sd / np.sqrt(n_reb))) if sd > 0 else 0.0
    tot_t = float(np.sum(turn_arr))
    be = float(np.sum(gross) / tot_t * 1e4) if tot_t > 0 else 0.0
    tim = float(np.mean(np.sum(np.abs(w_seq), axis=1) > 0) * 100.0)
    avg_legs = float(np.mean(np.sum(np.abs(w_seq) > 1e-9, axis=1)))

    # Long vs short contribution
    w_long = np.maximum(w_seq, 0.0)
    w_short = np.minimum(w_seq, 0.0)
    long_gross = float(np.sum(w_long * tot_r) * 100.0)
    short_gross = float(np.sum(w_short * tot_r) * 100.0)
    fund_tot = float(np.sum(w_seq * fn_sub) * 100.0)

    return {
        "n_reb": n_reb,
        "cum_net_pct": round(obs * 100.0, 2),
        "null_circ_mean_pct": round(float(np.mean(null_circ)) * 100.0, 2),
        "p_circ": round(p_circ, 4),
        "z_circ": round(z_circ, 2),
        "p_xs_coinperm": round(p_xs, 4),
        "t_net": round(t_net, 2),
        "be_bp": round(be, 1),
        "avg_turn": round(float(np.mean(turn_arr)), 2),
        "tim_pct": round(tim, 1),
        "avg_legs": round(avg_legs, 2),
        "long_gross_pct": round(long_gross, 1),
        "short_gross_pct": round(short_gross, 1),
        "fund_pct": round(fund_tot, 1),
        "y22": round(y22, 1),
        "y23": round(y23, 1),
        "y24": round(y24, 1),
    }


def run_deepdive() -> dict[str, Any]:
    t0_wall = time.monotonic()
    with tier1_light_slot(requested_workers=2, timeout_s=360.0), pinned_thread_env(1):
        mats = load_panel_matrices()
        fwd = compute_pit_forward_returns(mats, horizons_hours=(24, 72, 168))
        sigs = build_all_xs_signals(mats)

    syms = mats["symbols"]
    eval_idx = np.flatnonzero(mats["decision_ms"] >= EVAL_START_MS)
    t0, t1 = int(eval_idx[0]), int(eval_idx[-1]) + 1
    years = mats["years"][t0:t1]
    majors_mask = np.array([s in ("BTCUSDT", "ETHUSDT", "SOLUSDT") for s in syms])

    specs = [
        ("B3_clsr_level_neg", 24, "L2S2", None, False, None, "B3 24h L2S2 ALL"),
        ("B3_clsr_level_neg", 72, "L2S2", None, False, None, "B3 72h L2S2 ALL"),
        ("B3_clsr_level_neg", 168, "L2S2", None, False, None, "B3 168h L2S2 ALL"),
        ("B3_clsr_level_neg", 72, "L2S2", None, True, None, "B3 72h L2S2 EX_MAJORS"),
        ("B3_clsr_level_neg", 24, "L2S2", None, True, None, "B3 24h L2S2 EX_MAJORS"),
        ("B1_clsr_z30d_neg", 72, "L2S2", None, False, None, "B1 72h L2S2 ALL"),
        ("B1_clsr_z30d_neg", 72, "L2S2", None, False, 5, "B1 72h L2S2 hyst5"),
        ("B1_clsr_z30d_neg", 72, "L2S2", 1.5, False, None, "B1 72h L2S2 |z|>=1.5"),
        ("B1_clsr_z30d_neg", 72, "L2_THRESH", 1.5, False, None, "B1 72h L2_CASH z>=1.5"),
        ("B1_clsr_z30d_neg", 72, "L2_THRESH", 1.5, True, None, "B1 72h L2_CASH z>=1.5 EX_MAJ"),
        ("B1_clsr_z30d_neg", 72, "L2_THRESH", 2.0, False, None, "B1 72h L2_CASH z>=2.0"),
        ("A1_spot_abs_72h", 72, "L2S2", None, False, None, "A1 72h L2S2 ALL"),
        ("A1_spot_abs_72h", 72, "L2S2", 1.5, False, None, "A1 72h L2S2 |z|>=1.5"),
        ("A1_spot_abs_72h", 72, "L2_THRESH", 1.5, False, None, "A1 72h L2_CASH z>=1.5"),
        ("A1_spot_abs_72h", 72, "L2_THRESH", 2.0, False, None, "A1 72h L2_CASH z>=2.0"),
        ("A1_spot_abs_72h", 72, "S2_THRESH", 1.5, False, None, "A1 72h S2_CASH z<=-1.5"),
        ("A4_spot_abs_72h_spotdom", 72, "L2S2", 1.5, False, None, "A4 72h L2S2 |z|>=1.5"),
        ("A4_spot_abs_72h_spotdom", 72, "L2_THRESH", 1.5, False, None, "A4 72h L2_CASH z>=1.5"),
        ("D2_vol_adj_mom_168h", 72, "L2S2", None, False, None, "D2 72h L2S2 ALL"),
        ("D2_vol_adj_mom_168h", 72, "L2S2", None, False, 5, "D2 72h L2S2 hyst5"),
        ("D2_vol_adj_mom_168h", 72, "L2S2", None, True, 5, "D2 72h L2S2 hyst5 EX_MAJ"),
        ("D3_vol_adj_mom_336h", 72, "L2S2", None, False, None, "D3 72h L2S2 ALL"),
        ("D3_vol_adj_mom_336h", 72, "L2S2", None, False, 5, "D3 72h L2S2 hyst5"),
        ("D3_vol_adj_mom_336h", 168, "L2S2", None, False, 5, "D3 168h L2S2 hyst5"),
        ("D4_btc_resid_mom_168h", 72, "L2S2", None, False, 5, "D4 72h L2S2 hyst5"),
        ("C4_carry_plus_trend", 168, "L2S2", None, False, None, "C4 168h L2S2 ALL"),
        ("C4_carry_plus_trend", 168, "L2S2", None, False, 5, "C4 168h L2S2 hyst5"),
        ("C4_carry_plus_trend", 72, "L2S2", None, False, 5, "C4 72h L2S2 hyst5"),
        ("C6_fund_washout_noknife", 72, "L2_THRESH", 1.5, False, None, "C6 72h L2_CASH z>=1.5"),
        ("C6_fund_washout_noknife", 168, "L2_THRESH", 1.5, False, None, "C6 168h L2_CASH z>=1.5"),
    ]

    results = []
    for sname, hh, mode, th, exm, hk, lbl in specs:
        r = _eval_config(
            sigs[sname]["score"],
            fwd[hh]["price_ret"],
            fwd[hh]["long_fund"],
            years,
            majors_mask,
            t0=t0,
            t1=t1,
            hh=hh,
            mode=mode,
            thresh=th,
            ex_majors=exm,
            hysteresis_k=hk,
        )
        results.append({"label": lbl, "signal": sname, "horizon_h": hh, "mode": mode, **r})

    out = {"elapsed_s": round(time.monotonic() - t0_wall, 2), "results": results}
    DEEPDIVE_JSON_PATH.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return out


def main() -> None:
    out = run_deepdive()
    print(f"Deep-dive done in {out['elapsed_s']}s")
    hdr = (
        f"{'Label':30s} {'Cum%':>7s} {'Null%':>7s} {'p_cir':>6s} {'p_xs':>6s} "
        f"{'t_net':>6s} {'BE':>6s} {'Turn':>5s} {'TiM%':>5s} {'L/S gr%':>13s} {'22/23/24':>18s}"
    )
    print(hdr)
    for r in out["results"]:
        ls = f"{r['long_gross_pct']:+.0f}/{r['short_gross_pct']:+.0f}"
        ys = f"{r['y22']:+5.0f}/{r['y23']:+5.0f}/{r['y24']:+5.0f}"
        print(
            f"{r['label']:30s} {r['cum_net_pct']:+7.1f} {r['null_circ_mean_pct']:+7.1f} "
            f"{r['p_circ']:6.3f} {r['p_xs_coinperm']:6.3f} {r['t_net']:+6.2f} "
            f"{r['be_bp']:+6.1f} {r['avg_turn']:5.2f} {r['tim_pct']:5.1f} {ls:>13s} {ys:>18s}"
        )


if __name__ == "__main__":
    main()
