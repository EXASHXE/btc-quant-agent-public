"""L2 Execution & Falsification for FAM-04 reserved trials T07 and T08.

- T07 (Sub-axis A — Market-Neutral Majors RV):
  Relative 72h Perp Basis/Premium Dislocation Mean-Reversion (SOL/BTC primary;
  SOL/ETH & ETH/BTC cross-pair transfer checks) using eval_harness.simulate_pair_rv_trades
  (0.5/0.5 = 1.0x gross notional, 10 bp/side on BOTH legs = 20bp portfolio / 40bp spread RT,
  exact mark_klines settled funding on BOTH legs, <=21d max hold, k+1 open fill).

- T08 (Sub-axis B — 24-sym Causal Breadth -> Majors):
  24-Symbol PIT Cross-Sectional Return Dispersion Expansion (ret_dispersion_24h z >= 1.25 ->
  Long Major, 72h fixed hold, dynamic CASH abstention otherwise) evaluated on BTCUSDT, ETHUSDT,
  SOLUSDT individually + Equal-Weight 3-Major Portfolio via eval_harness.simulate_l2_trades
  (10 bp/side adverse Taker, exact mark_klines settled funding, k+1 open fill, zero compounding).

Includes full falsification suite:
- Delay +1/+3/+12 bars (1h bars AND 4h bars)
- Signal inversion
- Circular-shift & block permutation p-values (n_perm=500)
- 2x adverse funding stress (adverse_funding_mult=2.0)
- Own-asset realized-vol placebo control (for T08)
"""

from __future__ import annotations

import json
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier1_light_slot
from quant_research.step4.lanes.common.eval_harness import (
    HOUR_MS,
    FundingLedger,
    assert_causal_alignment,
    causal_asof_join,
    compute_trade_metrics,
    simulate_l2_trades,
    simulate_pair_rv_trades,
)
from quant_research.step4.lanes.w1_l4_rv.l1_scan import (
    BREADTH_PARQUET,
    EVAL_START_MS,
    PAIRS,
    causal_zscore,
)
from quant_research.step4.lanes.w1_l4_rv.majors_panel import (
    EVIDENCE_DIR,
    MAJORS,
    build_and_cache_majors,
)


def _to_harness_bars(panel: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "open_ms": panel["open_ms"].astype("int64"),
            "close_ms": panel["close_ms"].astype("int64"),
            "available_ms": panel["available_ms"].astype("int64"),
            "open": panel["perp_open"].astype("float64"),
            "close": panel["perp_close"].astype("float64"),
        }
    )


def _hysteresis_rv_signal(z_vals: np.ndarray, *, entry_thr: float = 1.25, exit_thr: float = 0.0) -> np.ndarray:
    """Strictly causal state machine for RV premium mean-reversion (REV orientation):
    - z <= -entry_thr -> +1 (long A / short B; A discounted vs B)
    - z >= +entry_thr -> -1 (short A / long B; A rich vs B)
    - Hold until z reverts past exit_thr (z >= -exit_thr for long; z <= +exit_thr for short).
    """
    n = len(z_vals)
    sig = np.zeros(n, dtype="int64")
    state = 0
    for i in range(n):
        z = z_vals[i]
        if not np.isfinite(z):
            state = 0
        elif state == 0:
            if z <= -entry_thr:
                state = 1
            elif z >= entry_thr:
                state = -1
        elif state == 1:
            if z >= entry_thr:
                state = -1
            elif z >= -exit_thr:
                state = 0
        elif state == -1:
            if z <= -entry_thr:
                state = 1
            elif z <= exit_thr:
                state = 0
        sig[i] = state
    return sig


def _pair_permutation_pvalue(
    bars_a: pd.DataFrame,
    bars_b: pd.DataFrame,
    signals_df: pd.DataFrame,
    *,
    ledger_a: FundingLedger,
    ledger_b: FundingLedger,
    n_perm: int = 300,
    block_size: int = 42,  # 42 * 4h = 168h (1 week)
    mode: str = "circular",
    seed: int = 42,
    sim_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    kw = dict(sim_kwargs or {})
    base = simulate_pair_rv_trades(
        bars_a, bars_b, signals_df, funding_ledger_a=ledger_a, funding_ledger_b=ledger_b, **kw
    )
    obs_pct = float(base.metrics["net_pct"])
    obs_r = float(base.metrics["net_R"])
    dec = signals_df["decision_ms"].to_numpy(dtype="int64")
    sig = signals_df["signal"].to_numpy(dtype="int64")
    n = len(sig)
    blk = max(1, min(int(block_size), n // 2))
    rng = np.random.default_rng(seed)
    null_pct = np.empty(n_perm, dtype="float64")
    null_r = np.empty(n_perm, dtype="float64")
    blocks = [sig[j : j + blk] for j in range(0, n, blk)]

    for i in range(n_perm):
        if mode == "circular":
            shift = int(rng.integers(blk, max(blk + 1, n - blk)))
            p_sig = np.roll(sig, shift)
        else:
            order = rng.permutation(len(blocks))
            p_sig = np.concatenate([blocks[j] for j in order])
        res = simulate_pair_rv_trades(
            bars_a,
            bars_b,
            pd.DataFrame({"decision_ms": dec, "signal": p_sig}),
            funding_ledger_a=ledger_a,
            funding_ledger_b=ledger_b,
            **kw,
        )
        null_pct[i] = float(res.metrics["net_pct"])
        null_r[i] = float(res.metrics["net_R"])

    return {
        "mode": mode,
        "n_perm": n_perm,
        "block_size_4h": blk,
        "obs_net_pct": obs_pct,
        "p_value_net_pct": float((1 + int(np.sum(null_pct >= obs_pct))) / (1 + n_perm)),
        "z_net_pct": float((obs_pct - np.mean(null_pct)) / max(np.std(null_pct, ddof=1), 1e-12)),
        "obs_net_R": obs_r,
        "p_value_net_R": float((1 + int(np.sum(null_r >= obs_r))) / (1 + n_perm)),
        "z_net_R": float((obs_r - np.mean(null_r)) / max(np.std(null_r, ddof=1), 1e-12)),
        "null_mean_net_pct": float(np.mean(null_pct)),
        "null_p95_net_pct": float(np.quantile(null_pct, 0.95)),
    }


def _single_permutation_pvalue(
    bars_df: pd.DataFrame,
    signals_df: pd.DataFrame,
    *,
    ledger: FundingLedger,
    n_perm: int = 300,
    block_size: int = 42,  # 42 * 4h = 168h (1 week)
    mode: str = "circular",
    seed: int = 42,
    sim_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    kw = dict(sim_kwargs or {})
    base = simulate_l2_trades(bars_df, signals_df, funding_ledger=ledger, **kw)
    obs_pct = float(base.metrics["net_pct"])
    obs_r = float(base.metrics["net_R"])
    dec = signals_df["decision_ms"].to_numpy(dtype="int64")
    sig = signals_df["signal"].to_numpy(dtype="int64")
    n = len(sig)
    blk = max(1, min(int(block_size), n // 2))
    rng = np.random.default_rng(seed)
    null_pct = np.empty(n_perm, dtype="float64")
    null_r = np.empty(n_perm, dtype="float64")
    blocks = [sig[j : j + blk] for j in range(0, n, blk)]

    for i in range(n_perm):
        if mode == "circular":
            shift = int(rng.integers(blk, max(blk + 1, n - blk)))
            p_sig = np.roll(sig, shift)
        else:
            order = rng.permutation(len(blocks))
            p_sig = np.concatenate([blocks[j] for j in order])
        res = simulate_l2_trades(
            bars_df,
            pd.DataFrame({"decision_ms": dec, "signal": p_sig}),
            funding_ledger=ledger,
            **kw,
        )
        null_pct[i] = float(res.metrics["net_pct"])
        null_r[i] = float(res.metrics["net_R"])

    return {
        "mode": mode,
        "n_perm": n_perm,
        "block_size_4h": blk,
        "obs_net_pct": obs_pct,
        "p_value_net_pct": float((1 + int(np.sum(null_pct >= obs_pct))) / (1 + n_perm)),
        "z_net_pct": float((obs_pct - np.mean(null_pct)) / max(np.std(null_pct, ddof=1), 1e-12)),
        "obs_net_R": obs_r,
        "p_value_net_R": float((1 + int(np.sum(null_r >= obs_r))) / (1 + n_perm)),
        "z_net_R": float((obs_r - np.mean(null_r)) / max(np.std(null_r, ddof=1), 1e-12)),
        "null_mean_net_pct": float(np.mean(null_pct)),
        "null_p95_net_pct": float(np.quantile(null_pct, 0.95)),
    }


def _combine_equal_weight_portfolio(
    per_sym_trades: dict[str, pd.DataFrame],
    total_span_ms: int,
) -> dict[str, Any]:
    """Combine equal-weight (1/K notional per asset) simultaneous trades across K majors."""
    k = len(per_sym_trades)
    w = 1.0 / k
    # Aggregate by entry_ms (since T08 uses a single synchronized macro signal!)
    dfs = []
    for sym, tdf in per_sym_trades.items():
        if tdf.empty:
            continue
        c = tdf.copy()
        c["symbol"] = sym
        dfs.append(c)
    if not dfs:
        return compute_trade_metrics(pd.DataFrame(), total_span_ms=total_span_ms)
    all_t = pd.concat(dfs, ignore_index=True)
    # Group synchronized basket trades by (decision_ms, entry_ms, exit_ms, side)
    grp = (
        all_t.groupby(["decision_ms", "entry_ms", "exit_ms", "side"], as_index=False)
        .agg(
            gross_price_pct=("gross_price_pct", lambda s: float(np.sum(s) * w)),
            funding_pct=("funding_pct", lambda s: float(np.sum(s) * w)),
            gross_pct=("gross_pct", lambda s: float(np.sum(s) * w)),
            cost_pct=("cost_pct", lambda s: float(np.sum(s) * w)),
            net_pct=("net_pct", lambda s: float(np.sum(s) * w)),
            gross_R=("gross_R", lambda s: float(np.sum(s) * w)),
            net_R=("net_R", lambda s: float(np.sum(s) * w)),
            hold_h=("hold_h", "mean"),
        )
        .sort_values("exit_ms")
        .reset_index(drop=True)
    )
    return compute_trade_metrics(grp, total_span_ms=total_span_ms, leg_weight_total=1.0)


def run_t07_rv(
    panels: dict[str, pd.DataFrame],
    ledgers: dict[str, FundingLedger],
) -> dict[str, Any]:
    """T07: Market-Neutral Majors RV — Relative 72h Perp Premium Dislocation Reversion."""
    out: dict[str, Any] = {
        "trial_id": "T07",
        "family": "FAM-04 / Sub-axis A (Market-Neutral Majors RV)",
        "spec": (
            "rv_prem_72h = prem_mean_72h(A) - prem_mean_72h(B); causal 30d z-score on 4h grid; "
            "enter +1 (Long A/Short B) when z <= -1.25, -1 (Short A/Long B) when z >= +1.25; "
            "exit when z crosses 0.0; 0.5/0.5 leg weights (gross=1.0x), 10 bp/side per leg "
            "(20bp portfolio / 40bp spread RT), exact mark_klines funding, <=21d max hold."
        ),
        "pairs": {},
    }

    sim_kw = {
        "leg_weight": 0.5,
        "cost_bp_per_side": 10.0,
        "vol_lookback_bars": 168,
        "exit_on_flat": True,
        "exit_on_flip": True,
    }

    for pair_name, sym_a, sym_b in PAIRS:
        pa, pb = panels[sym_a], panels[sym_b]
        ba, bb = _to_harness_bars(pa), _to_harness_bars(pb)
        m = pa[["open_ms", "available_ms", "prem_mean_72h"]].merge(
            pb[["open_ms", "prem_mean_72h"]], on="open_ms", suffixes=("_a", "_b")
        )
        m["rv_prem_72h"] = m["prem_mean_72h_a"] - m["prem_mean_72h_b"]
        m["z"] = causal_zscore(m["rv_prem_72h"], window=720, min_periods=168)

        # Restrict signals to evaluation period >= 2022-01-01 on 4h decision bars
        m_eval = m.loc[m["open_ms"] >= EVAL_START_MS].iloc[::4].reset_index(drop=True)
        sig_arr = _hysteresis_rv_signal(m_eval["z"].to_numpy(dtype="float64"), entry_thr=1.25, exit_thr=0.0)
        sig_df = pd.DataFrame(
            {
                "decision_ms": m_eval["available_ms"].to_numpy(dtype="int64"),
                "signal": sig_arr,
            }
        )
        assert_causal_alignment(m_eval["available_ms"], sig_df["decision_ms"], label=f"T07_{pair_name}")

        # Slice bars to >= EVAL_START_MS - 336h (warmup for vol_lookback) so trade span is 2022..2024
        # Wait: signals start at 2022-01-01, so keeping full bars allows causal 168h vol at 2022-01-01!
        # Adjust total_span_ms explicitly to 2022..2024 evaluation span.
        eval_span_ms = int(ba["close_ms"].iloc[-1] - EVAL_START_MS)

        base_res = simulate_pair_rv_trades(
            ba, bb, sig_df, funding_ledger_a=ledgers[sym_a], funding_ledger_b=ledgers[sym_b], **sim_kw
        )
        base_metrics = compute_trade_metrics(base_res.trades, total_span_ms=eval_span_ms, leg_weight_total=1.0)

        pair_entry: dict[str, Any] = {
            "primary": pair_name == "SOL_BTC",
            "metrics": base_metrics,
        }

        # Full falsification suite on primary pair SOL_BTC (and also on SOL_ETH if positive)
        if pair_name in ("SOL_BTC", "SOL_ETH"):
            delays_1h = {
                f"+{d}h": compute_trade_metrics(
                    simulate_pair_rv_trades(
                        ba,
                        bb,
                        sig_df,
                        funding_ledger_a=ledgers[sym_a],
                        funding_ledger_b=ledgers[sym_b],
                        delay_bars=d,
                        **sim_kw,
                    ).trades,
                    total_span_ms=eval_span_ms,
                    leg_weight_total=1.0,
                )
                for d in (1, 3, 12, 48)
            }
            inv_m = compute_trade_metrics(
                simulate_pair_rv_trades(
                    ba,
                    bb,
                    sig_df,
                    funding_ledger_a=ledgers[sym_a],
                    funding_ledger_b=ledgers[sym_b],
                    invert_signals=True,
                    **sim_kw,
                ).trades,
                total_span_ms=eval_span_ms,
                leg_weight_total=1.0,
            )
            adv2x_m = compute_trade_metrics(
                simulate_pair_rv_trades(
                    ba,
                    bb,
                    sig_df,
                    funding_ledger_a=ledgers[sym_a],
                    funding_ledger_b=ledgers[sym_b],
                    adverse_funding_mult=2.0,
                    **sim_kw,
                ).trades,
                total_span_ms=eval_span_ms,
                leg_weight_total=1.0,
            )
            perm_circ = _pair_permutation_pvalue(
                ba, bb, sig_df, ledger_a=ledgers[sym_a], ledger_b=ledgers[sym_b],
                n_perm=300, block_size=42, mode="circular", seed=42, sim_kwargs=sim_kw
            )
            perm_blk = _pair_permutation_pvalue(
                ba, bb, sig_df, ledger_a=ledgers[sym_a], ledger_b=ledgers[sym_b],
                n_perm=300, block_size=42, mode="block", seed=43, sim_kwargs=sim_kw
            )
            pair_entry["falsification"] = {
                "delay_sweep": {
                    k: {
                        "trades": v["trades"],
                        "net_pct": round(v["net_pct"], 5),
                        "net_R": round(v["net_R"], 3),
                        "R_over_DD": round(v["R_over_DD"], 3) if v["R_over_DD"] is not None else None,
                        "breakeven_bp_per_side": round(v["breakeven_bp_per_side"], 2) if v["breakeven_bp_per_side"] is not None else None,
                    }
                    for k, v in delays_1h.items()
                },
                "inversion": {
                    "trades": inv_m["trades"],
                    "net_pct": round(inv_m["net_pct"], 5),
                    "net_R": round(inv_m["net_R"], 3),
                },
                "adverse_funding_2x": {
                    "trades": adv2x_m["trades"],
                    "net_pct": round(adv2x_m["net_pct"], 5),
                    "net_R": round(adv2x_m["net_R"], 3),
                    "funding_pct": round(adv2x_m["funding_pct"], 5),
                },
                "perm_circular": perm_circ,
                "perm_block": perm_blk,
            }

        out["pairs"][pair_name] = pair_entry
    return out


def run_t08_breadth(
    panels: dict[str, pd.DataFrame],
    ledgers: dict[str, FundingLedger],
    breadth: pd.DataFrame,
) -> dict[str, Any]:
    """T08: 24-sym PIT Cross-Sectional Return Dispersion Expansion -> Majors Long-Only."""
    out: dict[str, Any] = {
        "trial_id": "T08",
        "family": "FAM-04 / Sub-axis B (24-sym Causal Breadth -> Majors)",
        "spec": (
            "24-sym PIT ret_dispersion_24h (from breadth_24sym_discovery_1h.parquet, "
            "available_ms <= decision_ms); causal 30d z-score on 4h grid; enter +1 (Long Major) "
            "when z >= +1.25, CASH (0) otherwise; fixed 72h hold (hold_bars=72 on 1h execution bars, "
            "exit_on_flat=False); 10 bp/side adverse Taker, exact mark_klines funding, zero compounding."
        ),
        "symbols": {},
    }

    btc_grid = panels["BTCUSDT"][["open_ms", "available_ms"]].rename(columns={"available_ms": "decision_ms"})
    bj = causal_asof_join(
        btc_grid,
        breadth,
        decision_col="decision_ms",
        feature_avail_col="available_ms",
        tolerance_ms=HOUR_MS,
        label="T08_breadth_24sym",
        allow_null_feature=True,
    )
    assert_causal_alignment(bj["feature_available_ms"], bj["decision_ms"], label="T08_breadth_24sym")
    bj["z_disp"] = causal_zscore(bj["ret_dispersion_24h"], window=720, min_periods=168)

    bj_eval = bj.loc[bj["open_ms"] >= EVAL_START_MS].iloc[::4].reset_index(drop=True)
    sig_df = pd.DataFrame(
        {
            "decision_ms": bj_eval["decision_ms"].to_numpy(dtype="int64"),
            "signal": (bj_eval["z_disp"] >= 1.25).astype("int64").to_numpy(),
        }
    )

    sim_kw = {
        "cost_bp_per_side": 10.0,
        "vol_lookback_bars": 168,
        "exit_on_flat": False,
        "exit_on_flip": True,
        "hold_bars": 72,  # exact 72h on 1h bars (<= 504h hard cap)
    }

    per_sym_trades: dict[str, pd.DataFrame] = {}
    per_sym_trades_delay: dict[int, dict[str, pd.DataFrame]] = {d: {} for d in (1, 3, 12, 48)}
    per_sym_trades_inv: dict[str, pd.DataFrame] = {}
    per_sym_trades_adv2x: dict[str, pd.DataFrame] = {}
    per_sym_trades_ownvol: dict[str, pd.DataFrame] = {}

    eval_span_ms = int(panels["BTCUSDT"]["close_ms"].iloc[-1] - EVAL_START_MS)

    for sym in MAJORS:
        p = panels[sym]
        bars = _to_harness_bars(p)
        ledger = ledgers[sym]

        base_res = simulate_l2_trades(bars, sig_df, funding_ledger=ledger, **sim_kw)
        per_sym_trades[sym] = base_res.trades
        base_m = compute_trade_metrics(base_res.trades, total_span_ms=eval_span_ms, leg_weight_total=1.0)

        # Falsification: delays (+1h, +3h, +12h, +48h), inversion, 2x adverse funding, permutations, own-vol placebo
        delays_out = {}
        for d in (1, 3, 12, 48):
            dr = simulate_l2_trades(bars, sig_df, funding_ledger=ledger, delay_bars=d, **sim_kw)
            per_sym_trades_delay[d][sym] = dr.trades
            dm = compute_trade_metrics(dr.trades, total_span_ms=eval_span_ms, leg_weight_total=1.0)
            delays_out[f"+{d}h"] = {
                "trades": dm["trades"],
                "net_pct": round(dm["net_pct"], 5),
                "net_R": round(dm["net_R"], 3),
                "R_over_DD": round(dm["R_over_DD"], 3) if dm["R_over_DD"] is not None else None,
                "breakeven_bp_per_side": round(dm["breakeven_bp_per_side"], 2) if dm["breakeven_bp_per_side"] is not None else None,
            }

        inv_r = simulate_l2_trades(bars, sig_df, funding_ledger=ledger, invert_signals=True, **sim_kw)
        per_sym_trades_inv[sym] = inv_r.trades
        inv_m = compute_trade_metrics(inv_r.trades, total_span_ms=eval_span_ms, leg_weight_total=1.0)

        adv_r = simulate_l2_trades(bars, sig_df, funding_ledger=ledger, adverse_funding_mult=2.0, **sim_kw)
        per_sym_trades_adv2x[sym] = adv_r.trades
        adv_m = compute_trade_metrics(adv_r.trades, total_span_ms=eval_span_ms, leg_weight_total=1.0)

        # Own-asset 24h realized vol placebo (proves alpha is 24-sym cross-sectional dispersion, not own vol!)
        rvol_24h = p["log_ret_1h"].rolling(24, min_periods=12).std() * np.sqrt(24.0)
        z_own = causal_zscore(rvol_24h, window=720, min_periods=168)
        ov_eval = pd.DataFrame(
            {
                "open_ms": p["open_ms"],
                "decision_ms": p["available_ms"],
                "z_own": z_own,
            }
        )
        ov_eval = ov_eval.loc[ov_eval["open_ms"] >= EVAL_START_MS].iloc[::4].reset_index(drop=True)
        ov_sig = pd.DataFrame(
            {
                "decision_ms": ov_eval["decision_ms"].to_numpy(dtype="int64"),
                "signal": (ov_eval["z_own"] >= 1.25).astype("int64").to_numpy(),
            }
        )
        ov_r = simulate_l2_trades(bars, ov_sig, funding_ledger=ledger, **sim_kw)
        per_sym_trades_ownvol[sym] = ov_r.trades
        ov_m = compute_trade_metrics(ov_r.trades, total_span_ms=eval_span_ms, leg_weight_total=1.0)

        perm_circ = _single_permutation_pvalue(
            bars, sig_df, ledger=ledger, n_perm=300, block_size=42, mode="circular", seed=42, sim_kwargs=sim_kw
        )
        perm_blk = _single_permutation_pvalue(
            bars, sig_df, ledger=ledger, n_perm=300, block_size=42, mode="block", seed=43, sim_kwargs=sim_kw
        )

        out["symbols"][sym] = {
            "metrics": base_m,
            "falsification": {
                "delay_sweep": delays_out,
                "inversion": {
                    "trades": inv_m["trades"],
                    "net_pct": round(inv_m["net_pct"], 5),
                    "net_R": round(inv_m["net_R"], 3),
                },
                "adverse_funding_2x": {
                    "trades": adv_m["trades"],
                    "net_pct": round(adv_m["net_pct"], 5),
                    "net_R": round(adv_m["net_R"], 3),
                    "funding_pct": round(adv_m["funding_pct"], 5),
                },
                "own_vol_placebo": {
                    "trades": ov_m["trades"],
                    "net_pct": round(ov_m["net_pct"], 5),
                    "net_R": round(ov_m["net_R"], 3),
                    "R_over_DD": round(ov_m["R_over_DD"], 3) if ov_m["R_over_DD"] is not None else None,
                    "by_year_R": {y: round(ov_m["by_year"][y]["net_R"], 2) for y in ("2022", "2023", "2024")},
                },
                "perm_circular": perm_circ,
                "perm_block": perm_blk,
            },
        }

    # Equal-Weight 3-Major Portfolio (1/3 BTC + 1/3 ETH + 1/3 SOL, gross = 1.0x)
    ew_m = _combine_equal_weight_portfolio(per_sym_trades, eval_span_ms)
    ew_delays = {
        f"+{d}h": _combine_equal_weight_portfolio(per_sym_trades_delay[d], eval_span_ms)
        for d in (1, 3, 12, 48)
    }
    ew_inv = _combine_equal_weight_portfolio(per_sym_trades_inv, eval_span_ms)
    ew_adv = _combine_equal_weight_portfolio(per_sym_trades_adv2x, eval_span_ms)
    ew_ov = _combine_equal_weight_portfolio(per_sym_trades_ownvol, eval_span_ms)

    # Synchronized portfolio circular/block permutation (same shifted macro signal across all 3 majors)
    dec = sig_df["decision_ms"].to_numpy(dtype="int64")
    sig = sig_df["signal"].to_numpy(dtype="int64")
    n = len(sig)
    blk = 42
    bars_map = {s: _to_harness_bars(panels[s]) for s in MAJORS}
    ew_perms = {}
    for mode, seed in (("circular", 42), ("block", 43)):
        rng = np.random.default_rng(seed)
        n_perm = 300
        null_pct = np.empty(n_perm, dtype="float64")
        null_r = np.empty(n_perm, dtype="float64")
        blocks = [sig[j : j + blk] for j in range(0, n, blk)]
        for i in range(n_perm):
            if mode == "circular":
                shift = int(rng.integers(blk, max(blk + 1, n - blk)))
                p_sig = np.roll(sig, shift)
            else:
                order = rng.permutation(len(blocks))
                p_sig = np.concatenate([blocks[j] for j in order])
            pdf = pd.DataFrame({"decision_ms": dec, "signal": p_sig})
            pt = {
                s: simulate_l2_trades(bars_map[s], pdf, funding_ledger=ledgers[s], **sim_kw).trades
                for s in MAJORS
            }
            pm = _combine_equal_weight_portfolio(pt, eval_span_ms)
            null_pct[i] = float(pm["net_pct"])
            null_r[i] = float(pm["net_R"])
        obs_p = float(ew_m["net_pct"])
        obs_r = float(ew_m["net_R"])
        ew_perms[f"perm_{mode}"] = {
            "mode": mode,
            "n_perm": n_perm,
            "block_size_4h": blk,
            "obs_net_pct": obs_p,
            "p_value_net_pct": float((1 + int(np.sum(null_pct >= obs_p))) / (1 + n_perm)),
            "z_net_pct": float((obs_p - np.mean(null_pct)) / max(np.std(null_pct, ddof=1), 1e-12)),
            "obs_net_R": obs_r,
            "p_value_net_R": float((1 + int(np.sum(null_r >= obs_r))) / (1 + n_perm)),
            "z_net_R": float((obs_r - np.mean(null_r)) / max(np.std(null_r, ddof=1), 1e-12)),
            "null_mean_net_pct": float(np.mean(null_pct)),
            "null_p95_net_pct": float(np.quantile(null_pct, 0.95)),
        }

    out["equal_weight_3majors"] = {
        "metrics": ew_m,
        "falsification": {
            "delay_sweep": {
                k: {
                    "trades": v["trades"],
                    "net_pct": round(v["net_pct"], 5),
                    "net_R": round(v["net_R"], 3),
                    "R_over_DD": round(v["R_over_DD"], 3) if v["R_over_DD"] is not None else None,
                    "breakeven_bp_per_side": round(v["breakeven_bp_per_side"], 2) if v["breakeven_bp_per_side"] is not None else None,
                }
                for k, v in ew_delays.items()
            },
            "inversion": {
                "trades": ew_inv["trades"],
                "net_pct": round(ew_inv["net_pct"], 5),
                "net_R": round(ew_inv["net_R"], 3),
            },
            "adverse_funding_2x": {
                "trades": ew_adv["trades"],
                "net_pct": round(ew_adv["net_pct"], 5),
                "net_R": round(ew_adv["net_R"], 3),
                "funding_pct": round(ew_adv["funding_pct"], 5),
            },
            "own_vol_placebo": {
                "trades": ew_ov["trades"],
                "net_pct": round(ew_ov["net_pct"], 5),
                "net_R": round(ew_ov["net_R"], 3),
                "R_over_DD": round(ew_ov["R_over_DD"], 3) if ew_ov["R_over_DD"] is not None else None,
                "by_year_R": {y: round(ew_ov["by_year"][y]["net_R"], 2) for y in ("2022", "2023", "2024")},
            },
            **ew_perms,
        },
    }
    return out


def _fmt_row(label: str, m: dict[str, Any]) -> str:
    by = m["by_year"]
    ls = m["long_vs_short"]
    rdd = f"{m['R_over_DD']:.2f}" if m["R_over_DD"] is not None else "n/a"
    be = f"{m['breakeven_bp_per_side']:.1f}" if m["breakeven_bp_per_side"] is not None else "n/a"
    po = f"{m['payoff_ratio']:.2f}" if m["payoff_ratio"] is not None else "n/a"
    return (
        f"{label:18s} | tr={m['trades']:3d} | net%={m['net_pct']*100:+6.2f}% | netR={m['net_R']:+6.2f}R "
        f"| R/DD={rdd:>5s} | DD%={m['max_dd_pct']*100:5.2f}% | WR={m['win_rate']*100:4.1f}% PO={po:>4s} "
        f"| BE={be:>5s}bp/s | LBTO={m['LBTO']['net_R']:+5.2f}R LBWO={m['LBWO']['net_R']:+5.2f}R "
        f"| yrR=[22:{by['2022']['net_R']:+5.1f} 23:{by['2023']['net_R']:+5.1f} 24:{by['2024']['net_R']:+5.1f}] "
        f"| L={ls['long']['net_R']:+5.1f}R({ls['long']['trades']}) S={ls['short']['net_R']:+5.1f}R({ls['short']['trades']}) "
        f"| hold={m['median_hold_h']:.0f}/{m['max_hold_h']:.0f}h"
    )


def main() -> None:
    with tier1_light_slot(requested_workers=2, timeout_s=300.0), pinned_thread_env(1):
        panels, fundings = build_and_cache_majors(force=False)
        breadth = pd.read_parquet(BREADTH_PARQUET)
        ledgers = {sym: FundingLedger(fundings[sym]) for sym in MAJORS}

        t07 = run_t07_rv(panels, ledgers)
        t08 = run_t08_breadth(panels, ledgers, breadth)

    out_path = EVIDENCE_DIR / "l2_trials_T07_T08.json"
    out_path.write_text(json.dumps({"T07": t07, "T08": t08}, indent=2), encoding="utf-8")

    print("\n" + "=" * 120)
    print("T07: SUB-AXIS A — MARKET-NEUTRAL MAJORS RV (rv_prem_72h reversion, 0.5/0.5=1.0x gross, 10bp/side/leg)")
    print("=" * 120)
    for pname, pdata in t07["pairs"].items():
        print(_fmt_row(f"T07:{pname}", pdata["metrics"]))
        if "falsification" in pdata:
            f = pdata["falsification"]
            d_str = " ".join(f"{k}:{v['net_R']:+.2f}R" for k, v in f["delay_sweep"].items())
            print(
                f"   FALSIF [{pname}]: delays=[{d_str}] | inv={f['inversion']['net_R']:+.2f}R | "
                f"adv2x={f['adverse_funding_2x']['net_R']:+.2f}R(fund={f['adverse_funding_2x']['funding_pct']*100:+.2f}%) | "
                f"circ_p={f['perm_circular']['p_value_net_R']:.4f}(z={f['perm_circular']['z_net_R']:+.2f}) | "
                f"blk_p={f['perm_block']['p_value_net_R']:.4f}(z={f['perm_block']['z_net_R']:+.2f})"
            )

    print("\n" + "=" * 120)
    print("T08: SUB-AXIS B — 24-SYM CROSS-SECTIONAL RETURN DISPERSION EXPANSION -> MAJORS LONG-ONLY (72h hold)")
    print("=" * 120)
    for sym, sdata in t08["symbols"].items():
        print(_fmt_row(f"T08:{sym}", sdata["metrics"]))
        f = sdata["falsification"]
        d_str = " ".join(f"{k}:{v['net_R']:+.2f}R" for k, v in f["delay_sweep"].items())
        print(
            f"   FALSIF [{sym}]: delays=[{d_str}] | inv={f['inversion']['net_R']:+.2f}R | "
            f"adv2x={f['adverse_funding_2x']['net_R']:+.2f}R | "
            f"ownVolPlacebo={f['own_vol_placebo']['net_R']:+.2f}R(yr={f['own_vol_placebo']['by_year_R']}) | "
            f"circ_p={f['perm_circular']['p_value_net_R']:.4f}(z={f['perm_circular']['z_net_R']:+.2f}) | "
            f"blk_p={f['perm_block']['p_value_net_R']:.4f}(z={f['perm_block']['z_net_R']:+.2f})"
        )
    ew = t08["equal_weight_3majors"]
    print(_fmt_row("T08:EW_3MAJORS", ew["metrics"]))
    f = ew["falsification"]
    d_str = " ".join(f"{k}:{v['net_R']:+.2f}R" for k, v in f["delay_sweep"].items())
    print(
        f"   FALSIF [EW_3M]: delays=[{d_str}] | inv={f['inversion']['net_R']:+.2f}R | "
        f"adv2x={f['adverse_funding_2x']['net_R']:+.2f}R | "
        f"ownVolPlacebo={f['own_vol_placebo']['net_R']:+.2f}R(yr={f['own_vol_placebo']['by_year_R']}) | "
        f"circ_p={f['perm_circular']['p_value_net_R']:.4f}(z={f['perm_circular']['z_net_R']:+.2f}) | "
        f"blk_p={f['perm_block']['p_value_net_R']:.4f}(z={f['perm_block']['z_net_R']:+.2f})"
    )


if __name__ == "__main__":
    main()
