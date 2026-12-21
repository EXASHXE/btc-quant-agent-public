"""One-shot zero-feedback Internal Audit (2026-01-01..2026-04-30) on frozen C3_T28 ONLY.

Strict isolation & immutability:
- Verifies SHA-256 of ALL 5 frozen files against `CANDIDATE_FREEZE_CONTRACT.json`.
- Evaluates ONLY `C3_T28` (zero eval of C1, C2, or C3_T26 on 2026-01..04).
- Loads ONLY `tier='selection', allow_selection=True` (2025-11..12 warmup) +
  `tier='internal_audit', allow_frozen_internal_audit=True` (2026-01..04).
- Enforces hard Sealed Holdout wall: max_ts_ms < 1777593600000 & max_available_ms <= 1777593600000.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier2_heavy_exclusive
from quant_research.step4.dev_loader import (
    DEV_CUTOFF_MS,
    SELECTION_END_MS,
    load_dev_dataset,
    load_funding,
    load_open_interest,
)
from quant_research.step4.lanes.common.eval_harness import (
    HOUR_MS,
    FundingLedger,
    assert_causal_alignment,
    build_funding_ledger,
)
from quant_research.step4.lanes.common.l3_simulator import (
    BINANCE_USDM_FILTERS,
    DEFAULT_ACCOUNT_EQUITY_USDT,
    L3SimulationResult,
    _max_drawdown_pair,
    compute_mtm_diagnostics,
    run_collision_invariance_2x2,
    simulate_l3_portfolio,
)
from quant_research.step4.lanes.l3_c3_xs_mn.policy import (
    BAR_MS as C3_BAR_MS,
)
from quant_research.step4.lanes.l3_c3_xs_mn.policy import (
    MAX_CONCURRENT_LEGS as C3_MAX_LEGS,
)
from quant_research.step4.lanes.l3_c3_xs_mn.policy import (
    REBALANCE_BARS as C3_REBALANCE_BARS,
)
from quant_research.step4.lanes.l3_c3_xs_mn.policy import (
    TRIAL_CONFIGS as C3_TRIAL_CONFIGS,
)
from quant_research.step4.lanes.l3_c3_xs_mn.policy import (
    build_xs_mn_intents,
    compute_max_continuous_leg_hold_h,
    extract_panel_matrices,
)
from quant_research.step4.universe import DEV_24_SYMBOLS, build_pit_tradable_mask

REPO_ROOT = Path(__file__).resolve().parents[8]
FREEZE_CONTRACT_PATH = Path(
    "/root/workspace/quant/evidence/PKG-STEP4-SWARM-BUS-20261221/CANDIDATE_FREEZE_CONTRACT.json"
)
OUT_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-INTERNAL-AUDIT-2026Q1")

WARMUP_START_MS = int(pd.Timestamp("2025-11-01T00:00:00Z").value // 10**6)
EVAL_START_MS = int(SELECTION_END_MS)  # 2026-01-01T00:00:00Z
EVAL_END_MS = int(DEV_CUTOFF_MS)  # 2026-05-01T00:00:00Z exclusive (1777593600000)
ACCOUNT_EQUITY_USDT = DEFAULT_ACCOUNT_EQUITY_USDT
AUDIT_MONTHS: tuple[str, ...] = ("2026-01", "2026-02", "2026-03", "2026-04")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_freeze_contract() -> dict[str, Any]:
    contract = json.loads(FREEZE_CONTRACT_PATH.read_text(encoding="utf-8"))
    frozen_map = contract["frozen_files_sha256"]
    for rel_path, expected in frozen_map.items():
        abs_path = REPO_ROOT / rel_path
        if not abs_path.is_file():
            raise FileNotFoundError(f"Frozen file missing: {abs_path}")
        actual = _sha256_file(abs_path)
        if actual != expected:
            raise AssertionError(
                f"SHA-256 mismatch on {rel_path}: actual={actual} expected={expected}"
            )
    assert len(frozen_map) == 5
    return contract


def _concat_and_assert_wall(d_sel: pd.DataFrame, d_aud: pd.DataFrame, ts_col: str, label: str) -> pd.DataFrame:
    parts = [df for df in (d_sel, d_aud) if not df.empty]
    if not parts:
        return pd.DataFrame()
    out = pd.concat(parts, ignore_index=True)
    out = (
        out.sort_values(ts_col, kind="mergesort")
        .drop_duplicates(subset=[ts_col], keep="last")
        .reset_index(drop=True)
    )
    max_ts = int(out[ts_col].max())
    max_av = int(out["available_ms"].max())
    assert max_ts < DEV_CUTOFF_MS, f"HOLDOUT VIOLATION {label}: max_{ts_col}={max_ts} >= {DEV_CUTOFF_MS}"
    assert max_av <= DEV_CUTOFF_MS, f"HOLDOUT VIOLATION {label}: max_available_ms={max_av} > {DEV_CUTOFF_MS}"
    return out


def _resample_5m_to_1h_causal(perp_5m: pd.DataFrame, *, symbol: str) -> pd.DataFrame:
    if perp_5m.empty:
        return pd.DataFrame(columns=["open_ms", "close_ms", "available_ms", "open", "high", "low", "close", "volume"])
    df = perp_5m.sort_values("open_ms", kind="mergesort").drop_duplicates("open_ms", keep="last").copy()
    df["hour_open_ms"] = (df["open_ms"].astype("int64") // HOUR_MS) * HOUR_MS
    df["hour_close_ms"] = df["hour_open_ms"] + HOUR_MS
    df = df.loc[df["available_ms"] <= df["hour_close_ms"]].copy()
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    agg = (
        df.groupby("hour_open_ms", sort=True, as_index=False)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
            max_avail_ms=("available_ms", "max"),
            close_ms=("hour_close_ms", "first"),
        )
        .rename(columns={"hour_open_ms": "open_ms"})
    )
    assert_causal_alignment(agg["max_avail_ms"], agg["close_ms"], label=f"{symbol}_1h")
    agg = agg.loc[(agg["open_ms"] >= WARMUP_START_MS) & (agg["open_ms"] < EVAL_END_MS)].copy()
    agg["available_ms"] = np.maximum(
        agg["close_ms"].to_numpy(dtype="int64"),
        agg["max_avail_ms"].to_numpy(dtype="int64"),
    )
    assert int(agg["available_ms"].max()) <= DEV_CUTOFF_MS
    return agg[["open_ms", "close_ms", "available_ms", "open", "high", "low", "close", "volume"]].reset_index(drop=True)


def _resample_5m_to_4h_perp(perp_5m: pd.DataFrame, *, symbol: str, grid_open_ms: np.ndarray) -> pd.DataFrame:
    grid_df = pd.DataFrame(
        {"open_ms": grid_open_ms, "close_ms": grid_open_ms + C3_BAR_MS, "decision_ms": grid_open_ms + C3_BAR_MS}
    )
    if perp_5m.empty:
        for c in ("open", "high", "low", "close", "volume"):
            grid_df[c] = np.nan
        return grid_df
    df = perp_5m.sort_values("open_ms", kind="mergesort").drop_duplicates("open_ms", keep="last").copy()
    df["bar_open_ms"] = (df["open_ms"].astype("int64") // C3_BAR_MS) * C3_BAR_MS
    df["bar_close_ms"] = df["bar_open_ms"] + C3_BAR_MS
    df = df.loc[df["available_ms"] <= df["bar_close_ms"]].copy()
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce")
    agg = (
        df.groupby("bar_open_ms", sort=True, as_index=False)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
            max_avail_ms=("available_ms", "max"),
        )
        .rename(columns={"bar_open_ms": "open_ms"})
    )
    assert_causal_alignment(agg["max_avail_ms"], agg["open_ms"] + C3_BAR_MS, label=f"{symbol}_4h")
    return grid_df.merge(agg[["open_ms", "open", "high", "low", "close", "volume"]], on="open_ms", how="left")


def _load_audit_inputs() -> tuple[dict[str, pd.DataFrame], dict[str, FundingLedger], pd.DataFrame, dict[str, Any]]:
    assert "HYPEUSDT" not in DEV_24_SYMBOLS, "HYPEUSDT MUST be excluded"
    t0 = time.monotonic()
    perp_cols = ["open_ms", "close_ms", "available_ms", "open", "high", "low", "close", "volume"]
    spot_cols = ["open_ms", "close_ms", "available_ms", "volume"]
    oi_cols = ["create_time_ms", "available_ms", "sum_open_interest"]

    grid_4h_open = np.arange(WARMUP_START_MS, EVAL_END_MS, C3_BAR_MS, dtype="int64")
    grid_4h_dec = grid_4h_open + C3_BAR_MS
    bars_1h_all: dict[str, pd.DataFrame] = {}
    ledgers_all: dict[str, FundingLedger] = {}
    panel_parts: list[pd.DataFrame] = []

    max_ts_seen = 0
    max_av_seen = 0
    audit: dict[str, Any] = {
        "symbols_count": len(DEV_24_SYMBOLS),
        "hypeusdt_excluded": True,
        "matic_tradable_4h_2026q1": 0,
        "ftm_tradable_4h_2026q1": 0,
        "sol_funding_intervals_2026q1": {},
        "sol_funding_mark_stale_count": 0,
        "sol_funding_max_mark_age_ms": 0,
        "oi_glitch_rows_dropped": {},
    }

    with tier2_heavy_exclusive(timeout_s=420.0), pinned_thread_env(1):
        for sym in DEV_24_SYMBOLS:
            p_sel = load_dev_dataset(
                sym, "klines", market_type="perp", frame="5m",
                tier="selection", allow_selection=True, start_ms=WARMUP_START_MS, columns=perp_cols,
            )
            p_aud = load_dev_dataset(
                sym, "klines", market_type="perp", frame="5m",
                tier="internal_audit", allow_frozen_internal_audit=True, columns=perp_cols,
            )
            s_sel = load_dev_dataset(
                sym, "klines", market_type="spot", frame="5m",
                tier="selection", allow_selection=True, start_ms=WARMUP_START_MS, columns=spot_cols,
            )
            s_aud = load_dev_dataset(
                sym, "klines", market_type="spot", frame="5m",
                tier="internal_audit", allow_frozen_internal_audit=True, columns=spot_cols,
            )
            mk_sel = load_dev_dataset(
                sym, "mark_klines", market_type="perp", frame="5m",
                tier="selection", allow_selection=True, start_ms=WARMUP_START_MS, columns=["open_ms", "close"],
            )
            mk_aud = load_dev_dataset(
                sym, "mark_klines", market_type="perp", frame="5m",
                tier="internal_audit", allow_frozen_internal_audit=True, columns=["open_ms", "close"],
            )
            oi_sel = load_open_interest(
                sym, tier="selection", allow_selection=True, start_ms=WARMUP_START_MS, columns=oi_cols,
            )
            oi_aud = load_open_interest(
                sym, tier="internal_audit", allow_frozen_internal_audit=True, columns=oi_cols,
            )
            fd_sel = load_funding(sym, tier="selection", allow_selection=True, start_ms=WARMUP_START_MS)
            fd_aud = load_funding(sym, tier="internal_audit", allow_frozen_internal_audit=True)

            perp_5m = _concat_and_assert_wall(p_sel, p_aud, "open_ms", f"{sym}_perp")
            spot_5m = _concat_and_assert_wall(s_sel, s_aud, "open_ms", f"{sym}_spot")
            mark_5m = _concat_and_assert_wall(mk_sel, mk_aud, "open_ms", f"{sym}_mark")
            oi_5m = _concat_and_assert_wall(oi_sel, oi_aud, "create_time_ms", f"{sym}_oi")
            fund_df = _concat_and_assert_wall(fd_sel, fd_aud, "funding_time_ms", f"{sym}_fund")

            for df, tc in (
                (perp_5m, "open_ms"),
                (spot_5m, "open_ms"),
                (mark_5m, "open_ms"),
                (oi_5m, "create_time_ms"),
                (fund_df, "funding_time_ms"),
            ):
                if not df.empty:
                    max_ts_seen = max(max_ts_seen, int(df[tc].max()))
                    max_av_seen = max(max_av_seen, int(df["available_ms"].max()))

            if not oi_5m.empty:
                oi_val = pd.to_numeric(oi_5m["sum_open_interest"], errors="coerce")
                bad = oi_val.isna() | (oi_val <= 0.0)
                if bad.any():
                    audit["oi_glitch_rows_dropped"][sym] = int(bad.sum())
                oi_5m = oi_5m.loc[~bad].reset_index(drop=True)

            led_df = build_funding_ledger(fund_df, mark_5m, max_mark_stale_ms=600_000, strict_mark_match=False)
            ledgers_all[sym] = FundingLedger(led_df)
            if sym == "SOLUSDT":
                f_q1 = led_df.loc[led_df["funding_time_ms"] >= EVAL_START_MS]
                iv = f_q1["interval_hours"].value_counts(dropna=False).to_dict()
                audit["sol_funding_intervals_2026q1"] = {str(k): int(v) for k, v in iv.items()}
                audit["sol_funding_mark_stale_count"] = int(f_q1["mark_stale"].sum())
                audit["sol_funding_max_mark_age_ms"] = (
                    int(f_q1["mark_age_ms"].max()) if not f_q1.empty and f_q1["mark_age_ms"].notna().any() else 0
                )

            bars_1h_all[sym] = _resample_5m_to_1h_causal(perp_5m, symbol=sym)

            p4 = _resample_5m_to_4h_perp(perp_5m, symbol=sym, grid_open_ms=grid_4h_open)
            p4.insert(0, "symbol", sym)
            m4_full = build_pit_tradable_mask(
                perp_5m, oi_df=oi_5m, spot_df=spot_5m, eval_ms=pd.Series(grid_4h_dec, dtype="int64")
            )
            m4_ps = build_pit_tradable_mask(
                perp_5m, oi_df=None, spot_df=spot_5m, eval_ms=pd.Series(grid_4h_dec, dtype="int64")
            )
            p4["tradable"] = m4_full["tradable"].to_numpy(dtype=bool)
            p4["tradable_perp_spot"] = m4_ps["tradable"].to_numpy(dtype=bool)

            q1_mask = grid_4h_dec >= EVAL_START_MS
            if sym == "MATICUSDT":
                audit["matic_tradable_4h_2026q1"] = int((p4["tradable"].to_numpy(dtype=bool) & q1_mask).sum())
            if sym == "FTMUSDT":
                audit["ftm_tradable_4h_2026q1"] = int((p4["tradable"].to_numpy(dtype=bool) & q1_mask).sum())

            clean_c = np.where(
                p4["tradable_perp_spot"].to_numpy(dtype=bool) & (p4["close"].to_numpy(dtype="float64") > 0.0),
                p4["close"].to_numpy(dtype="float64"),
                np.nan,
            )
            log_r = np.log(pd.Series(clean_c) / pd.Series(clean_c).shift(1))
            p4["rvol_30d"] = (log_r.rolling(180, min_periods=42).std() * np.sqrt(6.0)).to_numpy(dtype="float64")
            panel_parts.append(p4)

    assert max_ts_seen < DEV_CUTOFF_MS, f"max_ts_seen={max_ts_seen} >= {DEV_CUTOFF_MS}"
    assert max_av_seen <= DEV_CUTOFF_MS, f"max_av_seen={max_av_seen} > {DEV_CUTOFF_MS}"
    assert audit["matic_tradable_4h_2026q1"] == 0, "MATIC must have 0 tradable 4h bars in 2026Q1"
    assert audit["ftm_tradable_4h_2026q1"] == 0, "FTM must have 0 tradable 4h bars in 2026Q1"

    audit["max_ts_ms_seen"] = int(max_ts_seen)
    audit["max_available_ms_seen"] = int(max_av_seen)
    audit["max_ts_utc_seen"] = dt.datetime.fromtimestamp(max_ts_seen / 1000.0, tz=dt.UTC).isoformat()
    audit["max_available_utc_seen"] = dt.datetime.fromtimestamp(max_av_seen / 1000.0, tz=dt.UTC).isoformat()
    audit["build_elapsed_s"] = round(time.monotonic() - t0, 2)

    panel_4h = pd.concat(panel_parts, ignore_index=True)
    return bars_1h_all, ledgers_all, panel_4h, audit


def _slice_eval(res: L3SimulationResult) -> tuple[pd.DataFrame, dict[str, Any]]:
    hm = res.hourly_mtm
    if hm.empty:
        return hm, res.metrics
    mask = (hm["open_ms"] >= EVAL_START_MS) & (hm["open_ms"] < EVAL_END_MS)
    hm_ev = hm.loc[mask].reset_index(drop=True)
    sm_ev = res.sleeve_mtm.loc[mask].reset_index(drop=True)
    if not hm_ev.empty:
        hm_ev["equity_usdt"] = ACCOUNT_EQUITY_USDT + hm_ev["bar_pnl_usdt"].cumsum()
    diag = compute_mtm_diagnostics(hm_ev, sm_ev, account_equity_usdt=ACCOUNT_EQUITY_USDT)
    diag["trades"] = len(res.trades)
    return hm_ev, diag


def run_internal_audit_2026q1() -> dict[str, Any]:
    t0 = time.monotonic()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    contract = verify_freeze_contract()
    bars_1h_all, ledgers_all, panel_4h, data_audit = _load_audit_inputs()

    cfg = C3_TRIAL_CONFIGS["T28"]
    mats = extract_panel_matrices(panel_4h)
    intents = build_xs_mn_intents(
        panel_4h, cfg, eval_start_ms=EVAL_START_MS, eval_end_ms=EVAL_END_MS - C3_BAR_MS, mats=mats
    )
    bars_ev = {
        sym: b.loc[(b["open_ms"] >= EVAL_START_MS) & (b["open_ms"] < EVAL_END_MS)].reset_index(drop=True)
        for sym, b in bars_1h_all.items()
        if not b.empty
    }
    kw = {
        "funding_by_symbol": ledgers_all,
        "account_equity_usdt": ACCOUNT_EQUITY_USDT,
        "base_notional_usdt": ACCOUNT_EQUITY_USDT,
        "max_hold_ms": 504 * HOUR_MS,
        "max_concurrent_legs": C3_MAX_LEGS,
        "sizing_mode": "fixed_notional",
        "max_leg_leverage": 0.50,
        "max_gross_leverage": 2.0,
        "max_margin_leverage": 5.0,
        "vol_lookback_bars": 336,
        "vol_floor_pct": 0.01,
        "feasible_500_mode": True,
        "symbol_filters": BINANCE_USDM_FILTERS,
        "allow_same_sleeve_symbol_overlap": False,
    }

    r_base = simulate_l3_portfolio(bars_ev, intents, cost_bp_per_side=10.0, adverse_funding_mult=1.0, **kw)
    r_uncon = simulate_l3_portfolio(
        bars_ev, intents, cost_bp_per_side=10.0, adverse_funding_mult=1.0, **{**kw, "feasible_500_mode": False}
    )
    r_15 = simulate_l3_portfolio(bars_ev, intents, cost_bp_per_side=15.0, adverse_funding_mult=1.0, **kw)
    r_20 = simulate_l3_portfolio(bars_ev, intents, cost_bp_per_side=20.0, adverse_funding_mult=1.0, **kw)
    r_2x = simulate_l3_portfolio(bars_ev, intents, cost_bp_per_side=10.0, adverse_funding_mult=2.0, **kw)
    r_20_2x = simulate_l3_portfolio(bars_ev, intents, cost_bp_per_side=20.0, adverse_funding_mult=2.0, **kw)
    coll = run_collision_invariance_2x2(
        bars_ev, intents, tie_break_pair=("symbol_asc", "symbol_desc"),
        cost_bp_per_side=10.0, adverse_funding_mult=1.0, **kw,
    )

    hm_ev, d_base = _slice_eval(r_base)
    _, d_uncon = _slice_eval(r_uncon)
    _, d_15 = _slice_eval(r_15)
    _, d_20 = _slice_eval(r_20)
    _, d_2x = _slice_eval(r_2x)
    _, d_20_2x = _slice_eval(r_20_2x)

    tr = r_base.trades
    assert int((tr["symbol"] == "MATICUSDT").sum()) == 0 if not tr.empty else True
    assert int((tr["symbol"] == "FTMUSDT").sum()) == 0 if not tr.empty else True
    if not tr.empty:
        assert bool((tr["entry_ms"] >= EVAL_START_MS).all())
        assert bool((tr["exit_ms"] <= EVAL_END_MS).all())
        assert bool((tr["entry_ms"] >= tr["decision_ms"]).all())
        gross_on_notional = tr["gross_pnl_usdt"] / tr["notional_usdt"]
        be_bp = float((gross_on_notional.sum() / (2.0 * len(tr))) * 10_000.0)
        net_eq = tr["net_pct_on_equity"].to_numpy(dtype="float64")
        lbto_pct = float((np.sum(net_eq) - np.max(net_eq)) * 100.0)
        wr_pct = float(np.mean(net_eq > 0.0) * 100.0)
        hold_stats = compute_max_continuous_leg_hold_h(tr)
        max_cont_hold = max(
            float(hold_stats["max_trade_hold_h"]),
            float(hold_stats["max_continuous_same_side_hold_h"]),
        )
        ls_attr = {}
        for lbl, s_val in (("long", 1), ("short", -1)):
            sub = tr.loc[tr["side"] == s_val]
            ls_attr[lbl] = {
                "trades": len(sub),
                "net_pct": round(float(sub["net_pct_on_equity"].sum() * 100.0), 2),
                "price_pct": round(float(sub["price_pnl_usdt"].sum() / ACCOUNT_EQUITY_USDT * 100.0), 2),
                "funding_pct": round(float(sub["funding_usdt"].sum() / ACCOUNT_EQUITY_USDT * 100.0), 2),
                "cost_pct": round(float(sub["cost_usdt"].sum() / ACCOUNT_EQUITY_USDT * 100.0), 2),
                "win_rate_pct": round(float((sub["net_pnl_usdt"] > 0.0).mean() * 100.0), 1) if len(sub) else 0.0,
            }
        sym_pnl = (
            tr.groupby("symbol")["net_pct_on_equity"].sum().mul(100.0).sort_values(ascending=False).round(2).to_dict()
        )
    else:
        be_bp, lbto_pct, wr_pct, max_cont_hold = None, 0.0, 0.0, 0.0
        ls_attr = {}
        sym_pnl = {}

    # Monthly MTM attribution (2026-01..2026-04)
    monthly: dict[str, dict[str, Any]] = {}
    if not hm_ev.empty:
        ts_utc = pd.to_datetime(hm_ev["close_ms"].to_numpy(dtype="int64"), unit="ms", utc=True)
        for ym in AUDIT_MONTHS:
            m = ts_utc.strftime("%Y-%m") == ym
            if not m.any():
                monthly[ym] = {"net_pct": 0.0, "max_dd_pct": 0.0}
                continue
            bp = hm_ev.loc[m, "bar_pct"].to_numpy(dtype="float64")
            dd, _ = _max_drawdown_pair(bp)
            monthly[ym] = {
                "net_pct": round(float(np.sum(bp) * 100.0), 2),
                "max_dd_pct": round(float(dd * 100.0), 2),
            }

    # 18-phase clock invariance across 2026-01..04
    phase_nets: list[float] = []
    phase_rdds: list[float] = []
    phase_mdds: list[float] = []
    phase_rows: list[dict[str, Any]] = []
    for ph in range(C3_REBALANCE_BARS):
        cfg_p = replace(cfg, phase=ph)
        int_p = build_xs_mn_intents(
            panel_4h, cfg_p, eval_start_ms=EVAL_START_MS, eval_end_ms=EVAL_END_MS - C3_BAR_MS, mats=mats
        )
        rp = simulate_l3_portfolio(bars_ev, int_p, cost_bp_per_side=10.0, adverse_funding_mult=1.0, **kw)
        _, dp = _slice_eval(rp)
        npct = float(dp["net_pct"] * 100.0)
        rdd_p = float(dp["R_over_DD"]) if dp["R_over_DD"] is not None else 0.0
        mdd_p = float(dp["max_dd_pct"] * 100.0)
        phase_nets.append(npct)
        phase_rdds.append(rdd_p)
        phase_mdds.append(mdd_p)
        phase_rows.append(
            {"phase": ph, "trades": len(rp.trades), "net_pct": round(npct, 2), "R_over_DD": round(rdd_p, 2), "max_dd_pct": round(mdd_p, 2)}
        )

    phase_summary = {
        "n_phases": C3_REBALANCE_BARS,
        "n_positive": int(sum(x > 0.0 for x in phase_nets)),
        "mean_net_pct": round(float(np.mean(phase_nets)), 2),
        "median_net_pct": round(float(np.median(phase_nets)), 2),
        "min_net_pct": round(float(np.min(phase_nets)), 2),
        "max_net_pct": round(float(np.max(phase_nets)), 2),
        "mean_R_over_DD": round(float(np.mean(phase_rdds)), 2),
        "mean_max_dd_pct": round(float(np.mean(phase_mdds)), 2),
        "by_phase": phase_rows,
    }

    feas = r_base.feasibility
    skip_rate_pct = 100.0 * feas["n_orders_skipped"] / max(1, feas["n_orders_submitted"])
    peak_gross_lev = float(hm_ev["gross_notional_usdt"].max() / ACCOUNT_EQUITY_USDT) if not hm_ev.empty else 0.0
    avg_gross_lev = float(hm_ev["gross_notional_usdt"].mean() / ACCOUNT_EQUITY_USDT) if not hm_ev.empty else 0.0
    peak_margin_pct = float(feas["peak_margin_usage_pct"] * 100.0)
    min_eq = float(hm_ev["equity_usdt"].min()) if not hm_ev.empty else ACCOUNT_EQUITY_USDT
    liq = bool(feas["liquidation_breached"])
    coll_spread_pct = float(coll["relative_spread_pct"] * 100.0)

    net_pct = float(d_base["net_pct"] * 100.0)
    mdd_pct = float(d_base["max_dd_pct"] * 100.0)
    rdd = float(d_base["R_over_DD"]) if d_base["R_over_DD"] is not None else 0.0

    physics_gates = {
        "hold_le_504h": max_cont_hold <= 504.0 + 1e-6,
        "zero_liq": not liq,
        "peak_gross_lev_le_4x": peak_gross_lev <= 4.0 + 1e-6,
        "peak_margin_le_50pct": peak_margin_pct <= 50.0 + 1e-6,
        "min_equity_ge_200": min_eq >= 200.0,
        "coll_spread_le_2pct": coll_spread_pct <= 2.0 + 1e-6,
        "matic_fills_zero": True,
        "ftm_fills_zero": True,
    }
    physics_ok = bool(all(physics_gates.values()))

    if physics_ok and net_pct > 0.0 and mdd_pct <= 25.0:
        verdict = "PASS"
    elif physics_ok and -5.0 <= net_pct <= 0.0 and mdd_pct <= 20.0:
        verdict = "WATCHLIST"
    else:
        verdict = "FAIL"

    # Save required outputs
    hm_ev.to_parquet(OUT_DIR / "C3_T28_hourly_mtm_2026q1.parquet", index=False)
    if not tr.empty:
        tr.to_csv(OUT_DIR / "C3_T28_trades_2026q1.csv", index=False)

    payload = {
        "schema_version": "1.0",
        "executed_utc": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "freeze_commit_sha": contract["freeze_commit_sha"],
        "frozen_sha256_verified": True,
        "candidate_evaluated": "C3_T28",
        "other_candidates_evaluated": [],
        "tier": "internal_audit",
        "eval_window_utc": "2026-01-01T00:00:00Z..2026-05-01T00:00:00Z",
        "warmup_window_utc": "2025-11-01T00:00:00Z..2026-01-01T00:00:00Z",
        "verdict": verdict,
        "physics_gates": physics_gates,
        "data_audit": data_audit,
        "metrics_500_feasible": {
            "trades": len(tr),
            "win_rate_pct": round(wr_pct, 2),
            "net_pct": round(net_pct, 2),
            "net_R": round(float(d_base["net_R"]), 2),
            "mtm_R_over_DD": round(rdd, 2),
            "max_dd_pct": round(mdd_pct, 2),
            "worst_90d_dd_pct": round(float(d_base["worst_90d_rolling_dd_pct"] * 100.0), 2),
            "sharpe_daily_ann": round(float(d_base["sharpe_daily_ann"]), 2),
            "sortino_daily_ann": round(float(d_base["sortino_daily_ann"]), 2),
            "be_bp_per_side": round(be_bp, 2) if be_bp is not None else None,
            "lbto_net_pct": round(lbto_pct, 2),
            "skip_rate_pct": round(skip_rate_pct, 2),
            "n_orders_submitted": int(feas["n_orders_submitted"]),
            "n_orders_filled": int(feas["n_orders_filled"]),
            "n_orders_skipped": int(feas["n_orders_skipped"]),
            "skip_reasons": feas["skip_reasons"],
            "avg_gross_lev": round(avg_gross_lev, 3),
            "peak_gross_lev": round(peak_gross_lev, 3),
            "peak_margin_pct": round(peak_margin_pct, 2),
            "min_equity_usdt": round(min_eq, 2),
            "liquidation_breached": liq,
            "max_continuous_hold_h": round(max_cont_hold, 2),
        },
        "unconstrained_ref": {
            "trades": len(r_uncon.trades),
            "net_pct": round(float(d_uncon["net_pct"] * 100.0), 2),
            "net_R": round(float(d_uncon["net_R"]), 2),
            "mtm_R_over_DD": round(float(d_uncon["R_over_DD"]), 2) if d_uncon["R_over_DD"] is not None else None,
            "max_dd_pct": round(float(d_uncon["max_dd_pct"] * 100.0), 2),
            "sharpe_daily_ann": round(float(d_uncon["sharpe_daily_ann"]), 2),
        },
        "stress": {
            "cost_15bp_net_pct": round(float(d_15["net_pct"] * 100.0), 2),
            "cost_20bp_net_pct": round(float(d_20["net_pct"] * 100.0), 2),
            "adv_fund_2x_net_pct": round(float(d_2x["net_pct"] * 100.0), 2),
            "cost_20bp_adv_fund_2x_net_pct": round(float(d_20_2x["net_pct"] * 100.0), 2),
            "collision_2x2_spread_pct": round(coll_spread_pct, 3),
        },
        "monthly_mtm": monthly,
        "long_vs_short": ls_attr,
        "symbol_net_pct": sym_pnl,
        "phase_invariance_18": phase_summary,
        "elapsed_s": round(time.monotonic() - t0, 2),
    }
    (OUT_DIR / "INTERNAL_AUDIT_2026Q1_RESULTS.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    _write_markdown(payload, OUT_DIR / "INTERNAL_AUDIT_2026Q1_REPORT.md")
    return payload


def _write_markdown(data: dict[str, Any], path: Path) -> None:
    m = data["metrics_500_feasible"]
    u = data["unconstrained_ref"]
    s = data["stress"]
    p = data["phase_invariance_18"]
    da = data["data_audit"]
    lines = [
        f"# Step 4 One-Shot Internal Audit (2026-01..04) — **C3_T28: {data['verdict']}**",
        "",
        f"- **Freeze Commit**: `{data['freeze_commit_sha']}` (5/5 SHA-256 verified = `True`)",
        f"- **Window**: `{data['eval_window_utc']}` (warmup `{data['warmup_window_utc']}`)",
        f"- **Holdout Wall**: `max_ts_utc={da['max_ts_utc_seen']}` (`< 2026-05-01T00:00Z`), `MATIC/FTM=0/0` fills, `SOL` intervals=`{da['sol_funding_intervals_2026q1']}`, stale=`{da['sol_funding_mark_stale_count']}`.",
        "",
        "## Headline Results",
        "",
        "| Mode | Tr | Net% | NetR | R/DD | MDD% | W90d% | ShD | BEbp | LBTO% | Skip% | PkLev/Mgn | MinEq | HoldH | Liq |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
        (
            f"| **$500 Feasible** | {m['trades']} | {m['net_pct']:+.2f}% | {m['net_R']:+.2f} | "
            f"{m['mtm_R_over_DD']:.2f} | {m['max_dd_pct']:.2f}% | {m['worst_90d_dd_pct']:.2f}% | "
            f"{m['sharpe_daily_ann']:.2f} | {m['be_bp_per_side']} | {m['lbto_net_pct']:+.2f}% | "
            f"{m['skip_rate_pct']:.2f}% | {m['peak_gross_lev']:.2f}x/{m['peak_margin_pct']:.1f}% | "
            f"${m['min_equity_usdt']:.1f} | {m['max_continuous_hold_h']:.1f}h | {m['liquidation_breached']} |"
        ),
        (
            f"| Unconstrained Ref | {u['trades']} | {u['net_pct']:+.2f}% | {u['net_R']:+.2f} | "
            f"{u['mtm_R_over_DD']} | {u['max_dd_pct']:.2f}% | — | {u['sharpe_daily_ann']:.2f} | — | — | 0% | — | — | — | False |"
        ),
        "",
        f"- **Stress**: 15bp=`{s['cost_15bp_net_pct']:+.2f}%`, 20bp=`{s['cost_20bp_net_pct']:+.2f}%`, 2xF=`{s['adv_fund_2x_net_pct']:+.2f}%`, 20bp+2xF=`{s['cost_20bp_adv_fund_2x_net_pct']:+.2f}%`, 2x2 coll spread=`{s['collision_2x2_spread_pct']:.3f}%`.",
        f"- **18-Phase Clock Invariance**: **{p['n_positive']}/18 positive**, mean=`{p['mean_net_pct']:+.2f}%` (med `{p['median_net_pct']:+.2f}%`, min `{p['min_net_pct']:+.2f}%`, max `{p['max_net_pct']:+.2f}%`), mean R/DD=`{p['mean_R_over_DD']:.2f}`, mean MDD=`{p['mean_max_dd_pct']:.2f}%`.",
        "",
        "## Monthly MTM Attribution",
        "",
        "| Month | Net% | MaxDD% |",
        "|---|---:|---:|",
        *[f"| {ym} | {v['net_pct']:+.2f}% | {v['max_dd_pct']:.2f}% |" for ym, v in data["monthly_mtm"].items()],
        "",
        "## Long vs Short Attribution",
        "",
        "| Side | Tr | Net% | Price% | Fund% | Cost% | WR% |",
        "|---|---:|---:|---:|---:|---:|---:|",
        *[
            f"| {k} | {v['trades']} | {v['net_pct']:+.2f}% | {v['price_pct']:+.2f}% | {v['funding_pct']:+.2f}% | {v['cost_pct']:+.2f}% | {v['win_rate_pct']:.1f}% |"
            for k, v in data["long_vs_short"].items()
        ],
        "",
        f"- **Physics Gates**: `{data['physics_gates']}`",
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    res = run_internal_audit_2026q1()
    m = res["metrics_500_feasible"]
    s = res["stress"]
    p = res["phase_invariance_18"]
    print(f"=== INTERNAL AUDIT 2026Q1 C3_T28: {res['verdict']} ({res['elapsed_s']}s) ===")
    print(
        f"  $500 Feas: tr={m['trades']} net={m['net_pct']:+.2f}% R={m['net_R']:+.2f} R/DD={m['mtm_R_over_DD']:.2f} "
        f"MDD={m['max_dd_pct']:.2f}% ShD={m['sharpe_daily_ann']:+.2f} BE={m['be_bp_per_side']} LBTO={m['lbto_net_pct']:+.2f}% "
        f"skip={m['skip_rate_pct']:.2f}% lev={m['peak_gross_lev']:.2f}x mgn={m['peak_margin_pct']:.1f}% minEq=${m['min_equity_usdt']:.1f} hold={m['max_continuous_hold_h']:.1f}h liq={m['liquidation_breached']}"
    )
    print(f"  Uncon Ref: {res['unconstrained_ref']}")
    print(f"  Stress   : {s}")
    print(f"  Monthly  : {res['monthly_mtm']}")
    print(f"  L/S      : {res['long_vs_short']}")
    print(f"  18-Phase : {p['n_positive']}/18 pos, mean={p['mean_net_pct']:+.2f}%, med={p['median_net_pct']:+.2f}%, min={p['min_net_pct']:+.2f}%, max={p['max_net_pct']:+.2f}%, mean_RDD={p['mean_R_over_DD']:.2f}")
    print(f"  Wall     : max_ts={res['data_audit']['max_ts_utc_seen']} max_av={res['data_audit']['max_available_utc_seen']}")
    sys.exit(0)
