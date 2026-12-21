"""Formal L2 Evaluation, Full Falsification & Stability Plateau for T15 and T16.

FAM-08 / W2-SYN1-ABSORPTION-CROSS (Discovery tier ONLY: 2021-12 warmup, 2022-01..2024-12 eval):
- T15: FAM08_T15_SPOT_ABSORB_UNGATED_72H
  Ungated Spot Passive Limit Absorption: z_30d(ret_72h) - z_30d(ncvd_spot_72h), |z| >= 1.5,
  4h bars, 72h (18-bar) hold / flip exit (drops T05's perp_share_z_72h < 0 gate -> 1 fewer param).
- T16: FAM08_T16_SPOT_ABSORBED_BASIS_168H
  Spot-Absorbed Basis Dislocation: FAM-01 H2c (min_24h(prem_z_168) < -1.8 & d_prem_4h_z > +0.8)
  conditioned on min_24h(ret24_z) >= -1.5 (reject crash knives), 1h bars, 168h LONG-only + CASH.

All execution via quant_research.step4.lanes.common.eval_harness.
All data loading via tier='discovery' dev_loader inside tier1_light_slot + pinned_thread_env(1).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.dev_loader import load_dev_dataset, load_funding
from quant_research.step4.lanes.common.eval_harness import (
    HOUR_MS,
    FundingLedger,
    assert_causal_alignment,
    build_funding_ledger,
    compute_trade_metrics,
    run_delay_sweep,
    run_inversion_probe,
    run_permutation_pvalue,
    simulate_l2_trades,
)
from quant_research.step4.lanes.w1_l1_basis.data_panel import load_symbol_panel as load_basis_panel
from quant_research.step4.lanes.w1_l1_basis.l1_scan import enrich_features as enrich_basis_features
from quant_research.step4.lanes.w1_l3_flow.data_prep import SYMBOLS, load_symbol_bundle
from quant_research.step4.lanes.w1_l3_flow.l1_scan import CACHE_DIR as FLOW_CACHE_DIR
from quant_research.step4.lanes.w1_l3_flow.l1_scan import build_flow_features

EVIDENCE_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-W2-SYN1-CROSS")
EVAL_START_MS = int(pd.Timestamp("2022-01-01T00:00:00Z").value // 10**6)
EVAL_END_MS = int(pd.Timestamp("2025-01-01T00:00:00Z").value // 10**6)
EVAL_SPAN_MS = EVAL_END_MS - EVAL_START_MS
ZERO_FEE_START_MS = int(pd.Timestamp("2022-07-08T00:00:00Z").value // 10**6)
ZERO_FEE_END_MS = int(pd.Timestamp("2023-03-22T00:00:00Z").value // 10**6)


def load_eval_funding_ledgers() -> dict[str, FundingLedger]:
    """Load exact mark_klines-joined funding ledgers via eval_harness (tier='discovery')."""
    ledgers: dict[str, FundingLedger] = {}
    with tier1_light_slot(requested_workers=2, timeout_s=300.0), pinned_thread_env(1):
        for sym in SYMBOLS:
            fd = load_funding(sym, tier="discovery")
            mk = load_dev_dataset(
                sym,
                "mark_klines",
                market_type="perp",
                frame="5m",
                tier="discovery",
                columns=["open_ms", "close"],
            )
            ledgers[sym] = FundingLedger(build_funding_ledger(fd, mk, max_mark_stale_ms=600_000))
    return ledgers


def combine_ew_portfolio(
    trades_by_sym: dict[str, pd.DataFrame],
    symbols: tuple[str, ...],
    total_span_ms: int = EVAL_SPAN_MS,
) -> dict[str, Any]:
    """Equal-weight 1/N portfolio metrics with accurate average capital time-in-market."""
    n_syms = len(symbols)
    w = 1.0 / float(n_syms)
    parts = []
    for sym in symbols:
        t = trades_by_sym[sym]
        if t.empty:
            continue
        tc = t.copy()
        tc["symbol"] = sym
        for col in ("gross_price_pct", "funding_pct", "gross_pct", "cost_pct", "net_pct", "gross_R", "net_R"):
            tc[col] = tc[col] * w
        parts.append(tc)
    if not parts:
        return compute_trade_metrics(pd.DataFrame(), total_span_ms=total_span_ms, leg_weight_total=w)
    pooled = pd.concat(parts, ignore_index=True).sort_values("exit_ms", kind="mergesort").reset_index(drop=True)
    m = compute_trade_metrics(pooled, total_span_ms=total_span_ms, leg_weight_total=w)
    # Average capital utilization across the N symbols (gross notional = 1.0x when all N are active)
    if total_span_ms > 0:
        avg_tim = sum(
            float((trades_by_sym[s]["exit_ms"] - trades_by_sym[s]["entry_ms"]).sum()) / total_span_ms
            for s in symbols
            if not trades_by_sym[s].empty
        ) / float(n_syms)
        m["time_in_mkt_pct"] = float(min(1.0, avg_tim))
    return m


def compact_metrics(m: dict[str, Any]) -> dict[str, Any]:
    """Format eval_harness metrics cleanly (percentages in %, R in unit-risk)."""
    def r(v: Any, nd: int = 2) -> Any:
        if v is None:
            return None
        if isinstance(v, (int, np.integer)):
            return int(v)
        if isinstance(v, (float, np.floating)):
            return round(float(v), nd) if np.isfinite(v) else None
        return v

    return {
        "trades": int(m["trades"]),
        "net_pct": r(m["net_pct"] * 100.0, 2),
        "gross_pct": r(m["gross_pct"] * 100.0, 2),
        "gross_price_pct": r(m["gross_price_pct"] * 100.0, 2),
        "funding_pct": r(m["funding_pct"] * 100.0, 2),
        "cost_pct": r(m["cost_pct"] * 100.0, 2),
        "net_R": r(m["net_R"], 2),
        "mean_R": r(m["mean_R"], 4),
        "R_over_DD": r(m["R_over_DD"], 2),
        "max_dd_pct": r(m["max_dd_pct"] * 100.0, 2),
        "max_dd_R": r(m["max_dd_R"], 2),
        "win_rate_pct": r(m["win_rate"] * 100.0, 2),
        "payoff_ratio": r(m["payoff_ratio"], 3),
        "breakeven_bp_per_side": r(m["breakeven_bp_per_side"], 2),
        "LBTO": {"net_pct": r(m["LBTO"]["net_pct"] * 100.0, 2), "net_R": r(m["LBTO"]["net_R"], 2)},
        "LBWO": {"net_pct": r(m["LBWO"]["net_pct"] * 100.0, 2), "net_R": r(m["LBWO"]["net_R"], 2)},
        "by_year": {
            yr: {
                "trades": int(d["trades"]),
                "net_pct": r(d["net_pct"] * 100.0, 2),
                "net_R": r(d["net_R"], 2),
                "win_rate_pct": r(d["win_rate"] * 100.0, 2),
            }
            for yr, d in m["by_year"].items()
            if yr in ("2022", "2023", "2024")
        },
        "long_vs_short": {
            side: {
                "trades": int(d["trades"]),
                "net_pct": r(d["net_pct"] * 100.0, 2),
                "net_R": r(d["net_R"], 2),
                "win_rate_pct": r(d["win_rate"] * 100.0, 2),
            }
            for side, d in m["long_vs_short"].items()
        },
        "median_hold_h": r(m["median_hold_h"], 1),
        "max_hold_h": r(m["max_hold_h"], 1),
        "time_in_mkt_pct": r(m["time_in_mkt_pct"] * 100.0, 2),
    }


def _joint_portfolio_permutation(
    bars_map: dict[str, pd.DataFrame],
    sig_eval_map: dict[str, pd.DataFrame],
    ledgers: dict[str, FundingLedger],
    sim_kw: dict[str, Any],
    obs_pm: dict[str, Any],
    *,
    block_size: int,
    mode: str,
    n_perm: int = 200,
    seed: int = 42,
) -> dict[str, Any]:
    """Synchronized circular or block permutation across all 3 majors (preserves cross-asset corr)."""
    rng = np.random.default_rng(seed)
    n_eval = min(len(sig_eval_map[s]) for s in SYMBOLS)
    blk = max(1, min(int(block_size), n_eval // 2))
    obs_r = float(obs_pm["net_R"])
    obs_p = float(obs_pm["net_pct"])
    null_r = np.empty(n_perm, dtype="float64")
    null_p = np.empty(n_perm, dtype="float64")

    dec_arrs = {s: sig_eval_map[s]["decision_ms"].to_numpy()[:n_eval] for s in SYMBOLS}
    sig_arrs = {s: sig_eval_map[s]["signal"].to_numpy()[:n_eval] for s in SYMBOLS}

    if mode == "block":
        n_blocks = (n_eval + blk - 1) // blk
        block_slices = [slice(j * blk, min((j + 1) * blk, n_eval)) for j in range(n_blocks)]

    for i in range(n_perm):
        tmap: dict[str, pd.DataFrame] = {}
        if mode == "circular":
            shift = int(rng.integers(blk, max(blk + 1, n_eval - blk)))
            for s in SYMBOLS:
                p_df = pd.DataFrame({"decision_ms": dec_arrs[s], "signal": np.roll(sig_arrs[s], shift)})
                tmap[s] = simulate_l2_trades(bars_map[s], p_df, funding_ledger=ledgers[s], **sim_kw).trades
        else:
            order = rng.permutation(len(block_slices))
            for s in SYMBOLS:
                arr = sig_arrs[s]
                perm_sig = np.concatenate([arr[block_slices[j]] for j in order])
                p_df = pd.DataFrame({"decision_ms": dec_arrs[s], "signal": perm_sig})
                tmap[s] = simulate_l2_trades(bars_map[s], p_df, funding_ledger=ledgers[s], **sim_kw).trades
        pm_i = combine_ew_portfolio(tmap, SYMBOLS, EVAL_SPAN_MS)
        null_r[i] = float(pm_i["net_R"])
        null_p[i] = float(pm_i["net_pct"])

    sd_r = float(np.std(null_r, ddof=1)) if n_perm > 1 else 0.0
    sd_p = float(np.std(null_p, ddof=1)) if n_perm > 1 else 0.0
    return {
        "mode": mode,
        "block_size": blk,
        "n_perm": n_perm,
        "net_R_obs": round(obs_r, 2),
        "net_R_null_mean": round(float(np.mean(null_r)), 2),
        "net_R_null_p95": round(float(np.quantile(null_r, 0.95)), 2),
        "net_R_z": round((obs_r - float(np.mean(null_r))) / sd_r, 2) if sd_r > 0 else 0.0,
        "net_R_p": round(float((1 + int(np.sum(null_r >= obs_r))) / (1 + n_perm)), 4),
        "net_pct_obs": round(obs_p * 100.0, 2),
        "net_pct_null_mean": round(float(np.mean(null_p) * 100.0), 2),
        "net_pct_null_p95": round(float(np.quantile(null_p, 0.95) * 100.0), 2),
        "net_pct_z": round((obs_p - float(np.mean(null_p))) / sd_p, 2) if sd_p > 0 else 0.0,
        "net_pct_p": round(float((1 + int(np.sum(null_p >= obs_p))) / (1 + n_perm)), 4),
    }


def _run_full_battery(
    trial_id: str,
    description: str,
    bar_hours: int,
    hold_bars: int,
    bars_map: dict[str, pd.DataFrame],
    sig_eval_map: dict[str, pd.DataFrame],
    ledgers: dict[str, FundingLedger],
    *,
    circ_block: int,
    blk_block: int,
    n_perm: int = 200,
    include_btc_zero_fee: bool = False,
) -> tuple[dict[str, Any], dict[str, pd.DataFrame]]:
    sim_kw = {
        "cost_bp_per_side": 10.0,
        "max_hold_ms": 504 * HOUR_MS,
        "vol_lookback_bars": 168,
        "exit_on_flat": False,
        "exit_on_flip": True,
        "hold_bars": hold_bars,
    }

    per_symbol: dict[str, Any] = {}
    trades_by_sym: dict[str, pd.DataFrame] = {}

    for sym in SYMBOLS:
        bars = bars_map[sym]
        sig_df = sig_eval_map[sym]
        ledger = ledgers[sym]

        base = simulate_l2_trades(bars, sig_df, funding_ledger=ledger, **sim_kw)
        trades_by_sym[sym] = base.trades
        if not base.trades.empty:
            base.trades.to_csv(EVIDENCE_DIR / f"{trial_id}_{sym}_trades.csv", index=False)
        m_base = compute_trade_metrics(base.trades, total_span_ms=EVAL_SPAN_MS, leg_weight_total=1.0)

        # Delay sweep (+0/+1/+3/+12 bars)
        delays = run_delay_sweep(bars, sig_df, delays=(0, 1, 3, 12), funding_ledger=ledger, **sim_kw)
        delay_summary = {
            f"+{d}b({d*bar_hours}h)": {
                "trades": int(dm["trades"]),
                "net_pct": round(dm["net_pct"] * 100.0, 2),
                "net_R": round(dm["net_R"], 2),
                "R_over_DD": round(dm["R_over_DD"], 2) if dm["R_over_DD"] is not None else None,
                "be_bp": round(dm["breakeven_bp_per_side"], 2) if dm["breakeven_bp_per_side"] is not None else None,
            }
            for d, dm in delays.items()
        }

        # Inversion
        inv = run_inversion_probe(bars, sig_df, funding_ledger=ledger, **sim_kw)
        inv_summary = {
            "trades": int(inv["trades"]),
            "net_pct": round(inv["net_pct"] * 100.0, 2),
            "net_R": round(inv["net_R"], 2),
            "be_bp": round(inv["breakeven_bp_per_side"], 2) if inv["breakeven_bp_per_side"] is not None else None,
        }

        # 2x adverse funding
        f2x = simulate_l2_trades(bars, sig_df, funding_ledger=ledger, adverse_funding_mult=2.0, **sim_kw).metrics
        f2x_summary = {
            "trades": int(f2x["trades"]),
            "net_pct": round(f2x["net_pct"] * 100.0, 2),
            "net_R": round(f2x["net_R"], 2),
            "funding_pct": round(f2x["funding_pct"] * 100.0, 2),
            "R_over_DD": round(f2x["R_over_DD"], 2) if f2x["R_over_DD"] is not None else None,
        }

        # Circular + Block permutation p-values (on net_R and net_pct)
        pc_r = run_permutation_pvalue(
            bars, sig_df, n_perm=n_perm, block_size=circ_block, mode="circular",
            seed=42, funding_ledger=ledger, metric_key="net_R", **sim_kw,
        )
        pc_p = run_permutation_pvalue(
            bars, sig_df, n_perm=n_perm, block_size=circ_block, mode="circular",
            seed=42, funding_ledger=ledger, metric_key="net_pct", **sim_kw,
        )
        pb_r = run_permutation_pvalue(
            bars, sig_df, n_perm=n_perm, block_size=blk_block, mode="block",
            seed=101, funding_ledger=ledger, metric_key="net_R", **sim_kw,
        )
        pb_p = run_permutation_pvalue(
            bars, sig_df, n_perm=n_perm, block_size=blk_block, mode="block",
            seed=101, funding_ledger=ledger, metric_key="net_pct", **sim_kw,
        )

        zf_audit = None
        if include_btc_zero_fee and sym == "BTCUSDT" and not base.trades.empty:
            in_zf = (base.trades["entry_ms"] >= ZERO_FEE_START_MS) & (base.trades["entry_ms"] <= ZERO_FEE_END_MS)
            t_in = base.trades.loc[in_zf]
            t_out = base.trades.loc[~in_zf]
            m_out = compute_trade_metrics(t_out, total_span_ms=EVAL_SPAN_MS, leg_weight_total=1.0)
            zf_audit = {
                "in_zero_fee": {
                    "trades": len(t_in),
                    "net_pct": round(float(t_in["net_pct"].sum() * 100.0), 2),
                    "net_R": round(float(t_in["net_R"].sum()), 2),
                },
                "outside_zero_fee": {
                    "trades": len(t_out),
                    "net_pct": round(float(t_out["net_pct"].sum() * 100.0), 2),
                    "net_R": round(float(t_out["net_R"].sum()), 2),
                    "R_over_DD": round(m_out["R_over_DD"], 2) if m_out["R_over_DD"] is not None else None,
                    "be_bp": round(m_out["breakeven_bp_per_side"], 2)
                    if m_out["breakeven_bp_per_side"] is not None
                    else None,
                    "win_rate_pct": round(m_out["win_rate"] * 100.0, 1),
                },
            }

        per_symbol[sym] = {
            "metrics": compact_metrics(m_base),
            "falsification": {
                "delay_sweep": delay_summary,
                "inversion": inv_summary,
                "adverse_funding_2x": f2x_summary,
                "perm_circular": {
                    "block_size": circ_block,
                    "n_perm": n_perm,
                    "net_R_p": round(pc_r["p_value"], 4),
                    "net_R_z": round(pc_r["z_score"], 2),
                    "net_R_null_p95": round(pc_r["null_p95"], 2),
                    "net_pct_p": round(pc_p["p_value"], 4),
                    "net_pct_z": round(pc_p["z_score"], 2),
                },
                "perm_block": {
                    "block_size": blk_block,
                    "n_perm": n_perm,
                    "net_R_p": round(pb_r["p_value"], 4),
                    "net_R_z": round(pb_r["z_score"], 2),
                    "net_R_null_p95": round(pb_r["null_p95"], 2),
                    "net_pct_p": round(pb_p["p_value"], 4),
                    "net_pct_z": round(pb_p["z_score"], 2),
                },
            },
            "zero_fee_audit": zf_audit,
        }

    port_all = combine_ew_portfolio(trades_by_sym, SYMBOLS, EVAL_SPAN_MS)
    port_btc_eth = combine_ew_portfolio(trades_by_sym, ("BTCUSDT", "ETHUSDT"), EVAL_SPAN_MS)

    port_falsif: dict[str, Any] = {}
    for label, extra in [
        (f"delay_+1b({bar_hours}h)", {"delay_bars": 1}),
        (f"delay_+3b({3*bar_hours}h)", {"delay_bars": 3}),
        (f"delay_+12b({12*bar_hours}h)", {"delay_bars": 12}),
        ("inversion", {"invert_signals": True}),
        ("adverse_funding_2x", {"adverse_funding_mult": 2.0}),
    ]:
        tmap = {
            s: simulate_l2_trades(bars_map[s], sig_eval_map[s], funding_ledger=ledgers[s], **sim_kw, **extra).trades
            for s in SYMBOLS
        }
        pm = combine_ew_portfolio(tmap, SYMBOLS, EVAL_SPAN_MS)
        port_falsif[label] = {
            "trades": int(pm["trades"]),
            "net_pct": round(pm["net_pct"] * 100.0, 2),
            "net_R": round(pm["net_R"], 2),
            "R_over_DD": round(pm["R_over_DD"], 2) if pm["R_over_DD"] is not None else None,
            "be_bp": round(pm["breakeven_bp_per_side"], 2) if pm["breakeven_bp_per_side"] is not None else None,
        }

    port_falsif["joint_perm_circular"] = _joint_portfolio_permutation(
        bars_map, sig_eval_map, ledgers, sim_kw, port_all,
        block_size=circ_block, mode="circular", n_perm=n_perm, seed=42,
    )
    port_falsif["joint_perm_block"] = _joint_portfolio_permutation(
        bars_map, sig_eval_map, ledgers, sim_kw, port_all,
        block_size=blk_block, mode="block", n_perm=n_perm, seed=101,
    )

    return {
        "trial_id": trial_id,
        "description": description,
        "bar_hours": bar_hours,
        "hold_bars": hold_bars,
        "per_symbol": per_symbol,
        "portfolio_3majors_eqw": compact_metrics(port_all),
        "portfolio_btc_eth_eqw": compact_metrics(port_btc_eth),
        "portfolio_3majors_falsification": port_falsif,
    }, trades_by_sym


def run_t15_and_t16() -> dict[str, Any]:
    t0 = time.time()
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    ledgers = load_eval_funding_ledgers()

    # =========================================================================
    # T15: Ungated Spot Passive Limit Absorption (4h bars, |z|>=1.5, 72h hold)
    # =========================================================================
    bars_4h: dict[str, pd.DataFrame] = {}
    feats_4h: dict[str, pd.DataFrame] = {}
    sig_t15: dict[str, pd.DataFrame] = {}
    for sym in SYMBOLS:
        panel, _, _ = load_symbol_bundle(sym, bar_hours=4, cache_dir=FLOW_CACHE_DIR)
        bars_4h[sym] = panel
        f = build_flow_features(panel, bar_hours=4)
        feats_4h[sym] = f
        valid_spot = f["spot_available_ms"].notna()
        assert_causal_alignment(
            f.loc[valid_spot, "spot_available_ms"],
            f.loc[valid_spot, "decision_ms"],
            label=f"T15:{sym}:spot",
        )
        sub = f.loc[f["open_ms"] >= EVAL_START_MS].copy()
        abs_s = sub["H2_abs_spot_72h"].to_numpy(dtype=float)
        ok = sub["spot_available_ms"].notna().to_numpy()
        arr = np.where(ok & (abs_s >= 1.5), 1, np.where(ok & (abs_s <= -1.5), -1, 0)).astype("int64")
        sig_t15[sym] = pd.DataFrame({"decision_ms": sub["decision_ms"].to_numpy(dtype="int64"), "signal": arr})

    res_t15, _ = _run_full_battery(
        "T15",
        "FAM08_T15_SPOT_ABSORB_UNGATED_72H: z_30d(ret_72h) - z_30d(ncvd_spot_72h), |z|>=1.5, 4h bars, 72h hold/flip (no perp_share gate)",
        bar_hours=4,
        hold_bars=18,
        bars_map=bars_4h,
        sig_eval_map=sig_t15,
        ledgers=ledgers,
        circ_block=18,  # 72h
        blk_block=42,   # 168h
        n_perm=200,
        include_btc_zero_fee=True,
    )

    # Read-only +/-20% stability check for T15 (do NOT tune!): thr in {1.2, 1.5, 1.8} x hold in {14b(56h), 18b(72h), 22b(88h)}
    t15_stability: list[dict[str, Any]] = []
    for thr in (1.2, 1.5, 1.8):
        for hb in (14, 18, 22):
            tmap: dict[str, pd.DataFrame] = {}
            sym_r: dict[str, float] = {}
            for sym in SYMBOLS:
                f = feats_4h[sym]
                sub = f.loc[f["open_ms"] >= EVAL_START_MS]
                abs_s = sub["H2_abs_spot_72h"].to_numpy(dtype=float)
                ok = sub["spot_available_ms"].notna().to_numpy()
                arr = np.where(ok & (abs_s >= thr), 1, np.where(ok & (abs_s <= -thr), -1, 0)).astype("int64")
                sdf = pd.DataFrame({"decision_ms": sub["decision_ms"].to_numpy(dtype="int64"), "signal": arr})
                r_sim = simulate_l2_trades(
                    bars_4h[sym], sdf, funding_ledger=ledgers[sym],
                    cost_bp_per_side=10.0, max_hold_ms=504 * HOUR_MS, vol_lookback_bars=168,
                    exit_on_flat=False, exit_on_flip=True, hold_bars=hb,
                )
                tmap[sym] = r_sim.trades
                sym_r[sym] = round(r_sim.metrics["net_R"], 2)
            pm = combine_ew_portfolio(tmap, SYMBOLS, EVAL_SPAN_MS)
            by = pm["by_year"]
            t15_stability.append({
                "thr": thr,
                "hold_bars": hb,
                "hold_h": hb * 4,
                "is_frozen_center": (thr == 1.5 and hb == 18),
                "trades": int(pm["trades"]),
                "net_pct": round(pm["net_pct"] * 100.0, 2),
                "net_R": round(pm["net_R"], 2),
                "R_over_DD": round(pm["R_over_DD"], 2) if pm["R_over_DD"] is not None else None,
                "max_dd_pct": round(pm["max_dd_pct"] * 100.0, 2),
                "be_bp": round(pm["breakeven_bp_per_side"], 2) if pm["breakeven_bp_per_side"] is not None else None,
                "yr_net_pct": [round(by[str(y)]["net_pct"] * 100.0, 1) for y in (2022, 2023, 2024)],
                "sym_net_R": sym_r,
            })
    res_t15["stability_plateau_readonly"] = t15_stability

    # =========================================================================
    # T16: Spot-Absorbed Basis Dislocation (1h bars, H2c & min_24h(ret24_z)>=-1.5, 168h LONG)
    # =========================================================================
    with tier1_light_slot(requested_workers=2, timeout_s=300.0), pinned_thread_env(1):
        basis_panels = {sym: load_basis_panel(sym) for sym in SYMBOLS}
    basis_dfs = enrich_basis_features(basis_panels)

    bars_1h: dict[str, pd.DataFrame] = {}
    sig_t16: dict[str, pd.DataFrame] = {}
    for sym in SYMBOLS:
        df = basis_dfs[sym].copy()
        # Bit-exact ret24_z definition verified against FAM-01 L1 report:
        ret_24h = df["close"] / df["close"].shift(24) - 1.0
        mu_168 = ret_24h.rolling(168, min_periods=48).mean()
        sd_168 = ret_24h.rolling(168, min_periods=48).std().replace(0.0, np.nan)
        df["ret24_z"] = (ret_24h - mu_168) / sd_168
        df["ret24_z_min24"] = df["ret24_z"].rolling(24, min_periods=6).min()
        basis_dfs[sym] = df

        bars_1h[sym] = df[["open_ms", "close_ms", "available_ms", "open", "high", "low", "close"]].reset_index(drop=True)
        sub = df.loc[df["open_ms"] >= EVAL_START_MS]
        h2c = (sub["prem_z_168_min24"] < -1.8) & (sub["d_prem_4h_z"] > 0.8)
        cond = (h2c & (sub["ret24_z_min24"] >= -1.5)).fillna(False).astype("int64")
        sig_t16[sym] = pd.DataFrame({
            "decision_ms": sub["decision_ms"].to_numpy(dtype="int64"),
            "signal": cond.to_numpy(dtype="int64"),
        })

    res_t16, _ = _run_full_battery(
        "T16",
        "FAM08_T16_SPOT_ABSORBED_BASIS_168H: min_24h(prem_z_168)<-1.8 & d_prem_4h_z>+0.8 & min_24h(ret24_z)>=-1.5 -> LONG, 1h bars, 168h hold",
        bar_hours=1,
        hold_bars=168,
        bars_map=bars_1h,
        sig_eval_map=sig_t16,
        ledgers=ledgers,
        circ_block=24,   # 24h (matching w1_l1_basis)
        blk_block=168,   # 168h (matching w1_l1_basis)
        n_perm=200,
        include_btc_zero_fee=False,
    )

    # Read-only +/-20% stability check for T16 (do NOT tune!):
    # ret_gate in {-1.2, -1.5, -1.8} x hold_bars in {134h, 168h, 202h}
    t16_stability: list[dict[str, Any]] = []
    for rg in (-1.2, -1.5, -1.8):
        for hb in (134, 168, 202):
            tmap = {}
            sym_r = {}
            for sym in SYMBOLS:
                df = basis_dfs[sym]
                sub = df.loc[df["open_ms"] >= EVAL_START_MS]
                h2c = (sub["prem_z_168_min24"] < -1.8) & (sub["d_prem_4h_z"] > 0.8)
                cond = (h2c & (sub["ret24_z_min24"] >= rg)).fillna(False).astype("int64")
                sdf = pd.DataFrame({
                    "decision_ms": sub["decision_ms"].to_numpy(dtype="int64"),
                    "signal": cond.to_numpy(dtype="int64"),
                })
                r_sim = simulate_l2_trades(
                    bars_1h[sym], sdf, funding_ledger=ledgers[sym],
                    cost_bp_per_side=10.0, max_hold_ms=504 * HOUR_MS, vol_lookback_bars=168,
                    exit_on_flat=False, exit_on_flip=True, hold_bars=hb,
                )
                tmap[sym] = r_sim.trades
                sym_r[sym] = round(r_sim.metrics["net_R"], 2)
            pm = combine_ew_portfolio(tmap, SYMBOLS, EVAL_SPAN_MS)
            by = pm["by_year"]
            t16_stability.append({
                "ret_gate": rg,
                "hold_bars": hb,
                "hold_h": hb,
                "is_frozen_center": (rg == -1.5 and hb == 168),
                "trades": int(pm["trades"]),
                "net_pct": round(pm["net_pct"] * 100.0, 2),
                "net_R": round(pm["net_R"], 2),
                "R_over_DD": round(pm["R_over_DD"], 2) if pm["R_over_DD"] is not None else None,
                "max_dd_pct": round(pm["max_dd_pct"] * 100.0, 2),
                "be_bp": round(pm["breakeven_bp_per_side"], 2) if pm["breakeven_bp_per_side"] is not None else None,
                "yr_net_pct": [round(by[str(y)]["net_pct"] * 100.0, 1) for y in (2022, 2023, 2024)],
                "sym_net_R": sym_r,
            })
    res_t16["stability_plateau_readonly"] = t16_stability

    payload = {
        "lane": "FAM-08 / W2-SYN1-ABSORPTION-CROSS",
        "tier": "discovery",
        "eval_window": "2022-01-01..2024-12-31 (2021-12 warmup)",
        "trials_used": ["T15", "T16"],
        "elapsed_s": round(time.time() - t0, 1),
        "T15": res_t15,
        "T16": res_t16,
    }
    (EVIDENCE_DIR / "t15_t16_results.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def _print_summary(out: dict[str, Any]) -> None:
    for tid in ("T15", "T16"):
        r = out[tid]
        print(f"\n==================== {tid} ====================")
        print(r["description"])
        hdr = f"{'Target':14s} {'Tr':>4s} {'Net%':>7s} {'NetR':>7s} {'R/DD':>5s} {'MDD%':>6s} {'WR%':>5s} {'Pay':>5s} {'BEbp':>6s} {'LBTO%':>7s} {'LBWO%':>7s} {'22/23/24 Net%':>20s} {'L/S Net%':>15s} {'TiM%':>5s}"
        print(hdr)
        for lbl, m in [
            ("BTCUSDT", r["per_symbol"]["BTCUSDT"]["metrics"]),
            ("ETHUSDT", r["per_symbol"]["ETHUSDT"]["metrics"]),
            ("SOLUSDT", r["per_symbol"]["SOLUSDT"]["metrics"]),
            ("PORT_3MAJ", r["portfolio_3majors_eqw"]),
            ("PORT_BTC_ETH", r["portfolio_btc_eth_eqw"]),
        ]:
            by = m["by_year"]
            ys = f"{by['2022']['net_pct']:+.1f}/{by['2023']['net_pct']:+.1f}/{by['2024']['net_pct']:+.1f}"
            ls = m["long_vs_short"]
            lss = f"{ls['long']['net_pct']:+.1f}/{ls['short']['net_pct']:+.1f}"
            rdd = f"{m['R_over_DD']:.2f}" if m["R_over_DD"] is not None else "n/a"
            pay = f"{m['payoff_ratio']:.2f}" if m["payoff_ratio"] is not None else "n/a"
            be = f"{m['breakeven_bp_per_side']:.1f}" if m["breakeven_bp_per_side"] is not None else "n/a"
            print(
                f"{lbl:14s} {m['trades']:4d} {m['net_pct']:+7.2f} {m['net_R']:+7.2f} {rdd:>5s} "
                f"{m['max_dd_pct']:6.2f} {m['win_rate_pct']:5.1f} {pay:>5s} {be:>6s} "
                f"{m['LBTO']['net_pct']:+7.2f} {m['LBWO']['net_pct']:+7.2f} {ys:>20s} {lss:>15s} {m['time_in_mkt_pct']:5.1f}"
            )
        print("  -- Portfolio Falsification --")
        for fk, fv in r["portfolio_3majors_falsification"].items():
            print(f"    {fk:22s}: {fv}")
        print("  -- Per-Symbol Perm & Zero-Fee --")
        for sym in SYMBOLS:
            f = r["per_symbol"][sym]["falsification"]
            print(f"    {sym} circ={f['perm_circular']} blk={f['perm_block']}")
            if r["per_symbol"][sym]["zero_fee_audit"]:
                print(f"    {sym} zero_fee={r['per_symbol'][sym]['zero_fee_audit']}")
        print("  -- +/-20% Stability Plateau (read-only) --")
        for row in r["stability_plateau_readonly"]:
            print(f"    {row}")


if __name__ == "__main__":
    res = run_t15_and_t16()
    _print_summary(res)
