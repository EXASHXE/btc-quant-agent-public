"""Single-pass Step 4 Selection (2025-01-01..2025-12-31) runner for all 7 frozen alternatives.

Strict isolation & immutability guarantees:
- Verifies SHA-256 of ALL 5 frozen files against `CANDIDATE_FREEZE_CONTRACT.json` BEFORE reading data.
- Loads ONLY `tier='discovery'` (`2024-11-01..2025-01-01` causal warmup) +
  `tier='selection', allow_selection=True` (`2025-01-01..2026-01-01`).
- ZERO access to `internal_audit` (`2026-01..04`), Sealed Holdout (`>=2026-05-01`), or `HYPEUSDT`.
- Evaluates ONLY the 7 frozen alternatives:
  - C1: C1_T19, C1_T21, C1_T20
  - C2: C2_T23, C2_T24
  - C3: C3_T26, C3_T28
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from quant_research.step4.compute_gate import pinned_thread_env, tier2_heavy_exclusive
from quant_research.step4.dev_loader import (
    DISCOVERY_END_MS,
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
    compute_mtm_diagnostics,
    run_collision_invariance_2x2,
    simulate_l3_portfolio,
)
from quant_research.step4.lanes.l3_c1_majors.policy import (
    MAJORS,
    C1PolicyConfig,
    build_netted_intents_for_symbol,
)
from quant_research.step4.lanes.l3_c2_pa_vol.policy import (
    CONFIG_T23 as C2_CONFIG_T23,
)
from quant_research.step4.lanes.l3_c2_pa_vol.policy import (
    CONFIG_T24 as C2_CONFIG_T24,
)
from quant_research.step4.lanes.l3_c2_pa_vol.policy import (
    C2PolicyConfig,
    build_simulator_kwargs,
    build_symbol_panels,
    generate_intents,
)
from quant_research.step4.lanes.l3_c3_xs_mn.policy import (
    BAR_MS as C3_BAR_MS,
)
from quant_research.step4.lanes.l3_c3_xs_mn.policy import (
    MAX_CONCURRENT_LEGS as C3_MAX_LEGS,
)
from quant_research.step4.lanes.l3_c3_xs_mn.policy import (
    TRIAL_CONFIGS as C3_TRIAL_CONFIGS,
)
from quant_research.step4.lanes.l3_c3_xs_mn.policy import (
    PolicyConfig as C3PolicyConfig,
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
OUT_DIR = Path("/root/workspace/quant/evidence/PKG-STEP4-SELECTION-2025")

WARMUP_START_MS = int(pd.Timestamp("2024-11-01T00:00:00Z").value // 10**6)
EVAL_START_MS = int(DISCOVERY_END_MS)  # 2025-01-01T00:00:00Z
EVAL_END_MS = int(SELECTION_END_MS)  # 2026-01-01T00:00:00Z exclusive
FTM_CUTOFF_MS = int(pd.Timestamp("2025-01-06T09:00:00Z").value // 10**6)
ACCOUNT_EQUITY_USDT = DEFAULT_ACCOUNT_EQUITY_USDT


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_freeze_contract() -> dict[str, Any]:
    """Fail-closed SHA-256 verification of ALL 5 frozen files prior to reading any 2025 data."""
    contract = json.loads(FREEZE_CONTRACT_PATH.read_text(encoding="utf-8"))
    frozen_map = contract["frozen_files_sha256"]
    checked: dict[str, str] = {}
    for rel_path, expected in frozen_map.items():
        abs_path = REPO_ROOT / rel_path
        if not abs_path.is_file():
            raise FileNotFoundError(f"Frozen file missing: {abs_path}")
        actual = _sha256_file(abs_path)
        if actual != expected:
            raise AssertionError(
                f"SHA-256 mismatch on frozen file {rel_path}: actual={actual} expected={expected}"
            )
        checked[rel_path] = actual
    assert len(checked) == 5, f"Expected 5 frozen files, verified {len(checked)}"
    return contract


def _concat_warmup_selection(d_df: pd.DataFrame, s_df: pd.DataFrame, ts_col: str) -> pd.DataFrame:
    parts = [df for df in (d_df, s_df) if not df.empty]
    if not parts:
        return pd.DataFrame()
    out = pd.concat(parts, ignore_index=True)
    out = (
        out.sort_values(ts_col, kind="mergesort")
        .drop_duplicates(subset=[ts_col], keep="last")
        .reset_index(drop=True)
    )
    assert int(out[ts_col].max()) < EVAL_END_MS, (
        f"Data exceeded Selection wall: max {ts_col}={int(out[ts_col].max())} >= {EVAL_END_MS}"
    )
    return out


def _load_symbol_raw_warmup_sel(symbol: str) -> dict[str, pd.DataFrame]:
    perp_cols = [
        "open_ms", "close_ms", "available_ms", "open", "high", "low", "close",
        "volume", "quote_volume", "taker_buy_quote_volume", "taker_sell_quote_volume",
    ]
    spot_cols = [
        "open_ms", "close_ms", "available_ms", "open", "high", "low", "close",
        "volume", "quote_volume", "taker_buy_quote_volume", "taker_sell_quote_volume",
    ]
    p_d = load_dev_dataset(
        symbol, "klines", market_type="perp", frame="5m",
        tier="discovery", start_ms=WARMUP_START_MS, columns=perp_cols,
    )
    p_s = load_dev_dataset(
        symbol, "klines", market_type="perp", frame="5m",
        tier="selection", allow_selection=True, columns=perp_cols,
    )
    s_d = load_dev_dataset(
        symbol, "klines", market_type="spot", frame="5m",
        tier="discovery", start_ms=WARMUP_START_MS, columns=spot_cols,
    )
    s_s = load_dev_dataset(
        symbol, "klines", market_type="spot", frame="5m",
        tier="selection", allow_selection=True, columns=spot_cols,
    )
    mk_d = load_dev_dataset(
        symbol, "mark_klines", market_type="perp", frame="5m",
        tier="discovery", start_ms=WARMUP_START_MS, columns=["open_ms", "close"],
    )
    mk_s = load_dev_dataset(
        symbol, "mark_klines", market_type="perp", frame="5m",
        tier="selection", allow_selection=True, columns=["open_ms", "close"],
    )
    oi_cols = ["create_time_ms", "available_ms", "sum_open_interest", "count_long_short_ratio"]
    oi_d = load_open_interest(symbol, tier="discovery", start_ms=WARMUP_START_MS, columns=oi_cols)
    oi_s = load_open_interest(symbol, tier="selection", allow_selection=True, columns=oi_cols)
    fd_d = load_funding(symbol, tier="discovery", start_ms=WARMUP_START_MS)
    fd_s = load_funding(symbol, tier="selection", allow_selection=True)

    perp_5m = _concat_warmup_selection(p_d, p_s, "open_ms")
    spot_5m = _concat_warmup_selection(s_d, s_s, "open_ms")
    mark_5m = _concat_warmup_selection(mk_d, mk_s, "open_ms")
    oi_5m = _concat_warmup_selection(oi_d, oi_s, "create_time_ms")
    fund = _concat_warmup_selection(fd_d, fd_s, "funding_time_ms")

    # Strictly filter raw OI <= 0.0 glitch rows pre-asof.
    n_oi_glitch = 0
    if not oi_5m.empty:
        oi_val = pd.to_numeric(oi_5m["sum_open_interest"], errors="coerce")
        bad = oi_val.isna() | (oi_val <= 0.0)
        n_oi_glitch = int(bad.sum())
        oi_5m = oi_5m.loc[~bad].reset_index(drop=True)

    out: dict[str, Any] = {
        "perp_5m": perp_5m,
        "spot_5m": spot_5m,
        "mark_5m": mark_5m,
        "oi_5m": oi_5m,
        "funding": fund,
        "n_oi_glitch_dropped": n_oi_glitch,
    }
    if symbol in MAJORS:
        pr_d = load_dev_dataset(
            symbol, "premium_klines", market_type="perp", frame="5m",
            tier="discovery", start_ms=WARMUP_START_MS, columns=["open_ms", "close_ms", "available_ms", "close"],
        )
        pr_s = load_dev_dataset(
            symbol, "premium_klines", market_type="perp", frame="5m",
            tier="selection", allow_selection=True, columns=["open_ms", "close_ms", "available_ms", "close"],
        )
        out["prem_5m"] = _concat_warmup_selection(pr_d, pr_s, "open_ms")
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
    return agg[["open_ms", "close_ms", "available_ms", "open", "high", "low", "close", "volume"]].reset_index(drop=True)


def _resample_5m_to_4h_perp(perp_5m: pd.DataFrame, *, symbol: str, grid_open_ms: np.ndarray) -> pd.DataFrame:
    grid_df = pd.DataFrame({"open_ms": grid_open_ms, "close_ms": grid_open_ms + C3_BAR_MS, "decision_ms": grid_open_ms + C3_BAR_MS})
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


def build_selection_universe_artifacts() -> tuple[
    dict[str, dict[str, pd.DataFrame]],
    dict[str, pd.DataFrame],
    dict[str, FundingLedger],
    pd.DataFrame,
    pd.DataFrame,
    dict[str, Any],
]:
    """Load 24-sym warmup+selection strictly from DEV manifest & build causal breadth + 4h panel."""
    assert "HYPEUSDT" not in DEV_24_SYMBOLS, "HYPEUSDT MUST be excluded from DEV_24_SYMBOLS"
    t0 = time.monotonic()
    majors_raw: dict[str, dict[str, pd.DataFrame]] = {}
    bars_1h_all: dict[str, pd.DataFrame] = {}
    ledgers_all: dict[str, FundingLedger] = {}
    panel_4h_parts: list[pd.DataFrame] = []

    grid_1h_avail = np.arange(WARMUP_START_MS + HOUR_MS, EVAL_END_MS + 1, HOUR_MS, dtype="int64")
    grid_4h_open = np.arange(WARMUP_START_MS, EVAL_END_MS, C3_BAR_MS, dtype="int64")
    grid_4h_dec = grid_4h_open + C3_BAR_MS
    n_1h = len(grid_1h_avail)
    n_syms = len(DEV_24_SYMBOLS)

    trad_mat = np.zeros((n_1h, n_syms), dtype=bool)
    ret_4h_mat = np.full((n_1h, n_syms), np.nan, dtype="float64")
    ret_24h_mat = np.full((n_1h, n_syms), np.nan, dtype="float64")
    ret_72h_mat = np.full((n_1h, n_syms), np.nan, dtype="float64")

    data_audit: dict[str, Any] = {
        "symbols_loaded": list(DEV_24_SYMBOLS),
        "hypeusdt_excluded": True,
        "oi_glitch_rows_dropped": {},
        "sol_funding_intervals_2025": {},
        "sol_funding_mark_stale_count": 0,
        "sol_funding_max_mark_age_ms": 0,
        "ftm_last_tradable_1h_utc": None,
        "ftm_last_tradable_4h_utc": None,
        "matic_tradable_hours_2025": 0,
        "matic_tradable_4h_2025": 0,
    }

    with tier2_heavy_exclusive(timeout_s=420.0), pinned_thread_env(1):
        for s_idx, sym in enumerate(DEV_24_SYMBOLS):
            raw = _load_symbol_raw_warmup_sel(sym)
            if raw["n_oi_glitch_dropped"] > 0:
                data_audit["oi_glitch_rows_dropped"][sym] = int(raw["n_oi_glitch_dropped"])

            perp_5m = raw["perp_5m"]
            spot_5m = raw["spot_5m"]
            mark_5m = raw["mark_5m"]
            oi_5m = raw["oi_5m"]
            fund_df = raw["funding"]

            # Exact mark_klines funding ledger (handles SOL 2/4/8h cadence & null funding.mark_price)
            led_df = build_funding_ledger(fund_df, mark_5m, max_mark_stale_ms=600_000, strict_mark_match=False)
            ledgers_all[sym] = FundingLedger(led_df)
            if sym == "SOLUSDT":
                f25 = led_df.loc[led_df["funding_time_ms"] >= EVAL_START_MS]
                iv_counts = f25["interval_hours"].value_counts(dropna=False).to_dict()
                data_audit["sol_funding_intervals_2025"] = {str(k): int(v) for k, v in iv_counts.items()}
                data_audit["sol_funding_mark_stale_count"] = int(f25["mark_stale"].sum())
                data_audit["sol_funding_max_mark_age_ms"] = (
                    int(f25["mark_age_ms"].max()) if not f25.empty and f25["mark_age_ms"].notna().any() else 0
                )

            # 1h bars for L3 simulator (all 24 symbols)
            h1 = _resample_5m_to_1h_causal(perp_5m, symbol=sym)
            bars_1h_all[sym] = h1

            # Retain raw 5m streams for majors (C1/C2)
            if sym in MAJORS:
                majors_raw[sym] = {
                    "perp_5m": perp_5m,
                    "spot_5m": spot_5m,
                    "prem_5m": raw["prem_5m"],
                    "oi_5m": oi_5m,
                    "mark_5m": mark_5m,
                    "funding": fund_df,
                }

            # Causal PIT tradable mask on 1h breadth grid
            mask_1h = build_pit_tradable_mask(
                perp_5m, oi_df=oi_5m, spot_df=spot_5m, eval_ms=pd.Series(grid_1h_avail, dtype="int64")
            )
            trad_1h = mask_1h["tradable"].to_numpy(dtype=bool)
            trad_mat[:, s_idx] = trad_1h

            if sym == "FTMUSDT":
                act = np.flatnonzero(trad_1h & (grid_1h_avail >= EVAL_START_MS))
                data_audit["ftm_last_tradable_1h_utc"] = (
                    dt.datetime.fromtimestamp(int(grid_1h_avail[act[-1]]) / 1000.0, tz=dt.UTC).isoformat()
                    if len(act)
                    else None
                )
            if sym == "MATICUSDT":
                data_audit["matic_tradable_hours_2025"] = int(
                    (trad_1h & (grid_1h_avail >= EVAL_START_MS)).sum()
                )

            # Aligned 1h closes for 24-sym breadth returns
            g1 = pd.DataFrame({"available_ms": grid_1h_avail})
            if not h1.empty:
                c_al = g1.merge(h1[["available_ms", "close"]], on="available_ms", how="left")
                c_s = pd.to_numeric(c_al["close"], errors="coerce")
                r4 = (c_s / c_s.shift(4) - 1.0).to_numpy(dtype="float64")
                r24 = (c_s / c_s.shift(24) - 1.0).to_numpy(dtype="float64")
                r72 = (c_s / c_s.shift(72) - 1.0).to_numpy(dtype="float64")
                ret_4h_mat[:, s_idx] = np.where(trad_1h, r4, np.nan)
                ret_24h_mat[:, s_idx] = np.where(trad_1h, r24, np.nan)
                ret_72h_mat[:, s_idx] = np.where(trad_1h, r72, np.nan)

            # 4h panel row for C3 (exact policy.py column contract)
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

            if sym == "FTMUSDT":
                act4 = np.flatnonzero(p4["tradable"].to_numpy(dtype=bool) & (grid_4h_dec >= EVAL_START_MS))
                data_audit["ftm_last_tradable_4h_utc"] = (
                    dt.datetime.fromtimestamp(int(grid_4h_dec[act4[-1]]) / 1000.0, tz=dt.UTC).isoformat()
                    if len(act4)
                    else None
                )
            if sym == "MATICUSDT":
                data_audit["matic_tradable_4h_2025"] = int(
                    (p4["tradable"].to_numpy(dtype=bool) & (grid_4h_dec >= EVAL_START_MS)).sum()
                )

            # Causal OI as-of joins (base +5m and +60m extra latency)
            if not oi_5m.empty:
                oi_clean = (
                    oi_5m[["available_ms", "count_long_short_ratio"]]
                    .assign(
                        available_ms=lambda d: pd.to_numeric(d["available_ms"], errors="raise").astype("int64"),
                        count_long_short_ratio=lambda d: pd.to_numeric(d["count_long_short_ratio"], errors="coerce"),
                    )
                    .dropna(subset=["count_long_short_ratio"])
                    .sort_values("available_ms", kind="mergesort")
                    .drop_duplicates("available_ms", keep="last")
                )
                oi_clean["clsr_avail_ms"] = oi_clean["available_ms"]
                j0 = pd.merge_asof(
                    p4[["decision_ms"]], oi_clean, left_on="decision_ms", right_on="available_ms",
                    direction="backward", tolerance=4 * HOUR_MS,
                )
                v0 = j0["clsr_avail_ms"].notna()
                assert_causal_alignment(j0.loc[v0, "clsr_avail_ms"], j0.loc[v0, "decision_ms"], label=f"{sym}_c3_oi0")
                p4["count_long_short_ratio"] = j0["count_long_short_ratio"].to_numpy(dtype="float64")

                oi_lag = oi_clean.copy()
                oi_lag["available_ms"] = oi_lag["available_ms"] + HOUR_MS
                oi_lag["clsr_avail_ms"] = oi_lag["available_ms"]
                j60 = pd.merge_asof(
                    p4[["decision_ms"]], oi_lag, left_on="decision_ms", right_on="available_ms",
                    direction="backward", tolerance=4 * HOUR_MS,
                )
                v60 = j60["clsr_avail_ms"].notna()
                assert_causal_alignment(j60.loc[v60, "clsr_avail_ms"], j60.loc[v60, "decision_ms"], label=f"{sym}_c3_oi60")
                p4["clsr_lag60m"] = j60["count_long_short_ratio"].to_numpy(dtype="float64")
            else:
                p4["count_long_short_ratio"] = np.nan
                p4["clsr_lag60m"] = np.nan

            # Causal 30d realized vol on 4h clean closes
            clean_c = np.where(p4["tradable_perp_spot"].to_numpy(dtype=bool) & (p4["close"].to_numpy(dtype="float64") > 0.0), p4["close"].to_numpy(dtype="float64"), np.nan)
            log_r = np.log(pd.Series(clean_c) / pd.Series(clean_c).shift(1))
            p4["rvol_30d"] = (log_r.rolling(180, min_periods=42).std() * np.sqrt(6.0)).to_numpy(dtype="float64")
            panel_4h_parts.append(p4)

    def _pct_pos(mat: np.ndarray) -> np.ndarray:
        fin = np.isfinite(mat)
        den = fin.sum(axis=1)
        num = (fin & (mat > 0.0)).sum(axis=1)
        out = np.full(mat.shape[0], np.nan, dtype="float64")
        ok = den > 0
        out[ok] = num[ok] / den[ok]
        return out

    breadth_1h = pd.DataFrame(
        {
            "open_ms": grid_1h_avail - HOUR_MS,
            "available_ms": grid_1h_avail,
            "n_tradable": trad_mat.sum(axis=1).astype("int32"),
            "pct_pos_ret_4h": _pct_pos(ret_4h_mat),
            "pct_pos_ret_24h": _pct_pos(ret_24h_mat),
            "pct_pos_ret_72h": _pct_pos(ret_72h_mat),
        }
    )
    panel_4h = pd.concat(panel_4h_parts, ignore_index=True)

    # Explicit PIT assertions on MATIC and FTM!
    assert data_audit["matic_tradable_hours_2025"] == 0, "MATICUSDT must have 0 tradable hours in 2025"
    assert data_audit["matic_tradable_4h_2025"] == 0, "MATICUSDT must have 0 tradable 4h bars in 2025"
    if data_audit["ftm_last_tradable_1h_utc"] is not None:
        ftm_last_1h = int(pd.Timestamp(data_audit["ftm_last_tradable_1h_utc"]).value // 10**6)
        assert ftm_last_1h <= FTM_CUTOFF_MS + HOUR_MS, f"FTM tradable past cutoff: {data_audit['ftm_last_tradable_1h_utc']}"

    data_audit["build_elapsed_s"] = round(time.monotonic() - t0, 2)
    return majors_raw, bars_1h_all, ledgers_all, breadth_1h, panel_4h, data_audit


def _slice_eval_mtm(res: L3SimulationResult) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    hm = res.hourly_mtm
    if hm.empty:
        return hm, res.sleeve_mtm, res.metrics
    mask = (hm["open_ms"] >= EVAL_START_MS) & (hm["open_ms"] < EVAL_END_MS)
    hm_ev = hm.loc[mask].reset_index(drop=True)
    sm_ev = res.sleeve_mtm.loc[mask].reset_index(drop=True)
    if not hm_ev.empty:
        hm_ev["equity_usdt"] = ACCOUNT_EQUITY_USDT + hm_ev["bar_pnl_usdt"].cumsum()
    diag = compute_mtm_diagnostics(hm_ev, sm_ev, account_equity_usdt=ACCOUNT_EQUITY_USDT)
    diag["trades"] = len(res.trades)
    return hm_ev, sm_ev, diag


def _extract_metrics_bundle(
    alt_id: str,
    res_base: L3SimulationResult,
    res_15: L3SimulationResult,
    res_20: L3SimulationResult,
    res_2x: L3SimulationResult,
    res_20_2x: L3SimulationResult,
    coll_2x2: dict[str, Any],
    oi_60m: dict[str, Any] | None,
    *,
    is_c3: bool = False,
) -> tuple[dict[str, Any], pd.DataFrame]:
    hm_ev, _, diag = _slice_eval_mtm(res_base)
    _, _, d15 = _slice_eval_mtm(res_15)
    _, _, d20 = _slice_eval_mtm(res_20)
    _, _, d2x = _slice_eval_mtm(res_2x)
    _, _, d20_2x = _slice_eval_mtm(res_20_2x)

    tr = res_base.trades
    n_tr = len(tr)
    if n_tr > 0:
        assert bool((tr["entry_ms"] >= EVAL_START_MS).all()), f"{alt_id}: pre-2025 entry leaked!"
        assert bool((tr["exit_ms"] <= EVAL_END_MS).all()), f"{alt_id}: post-2025 exit leaked!"
        assert bool((tr["entry_ms"] >= tr["decision_ms"]).all()), f"{alt_id}: k0 leak!"
        # MATIC/FTM explicit zero stale-tail fill assertions
        n_matic = int((tr["symbol"] == "MATICUSDT").sum())
        assert n_matic == 0, f"{alt_id}: MATICUSDT had {n_matic} fills in 2025!"
        ftm_tr = tr.loc[tr["symbol"] == "FTMUSDT"]
        if not ftm_tr.empty:
            assert int((ftm_tr["entry_ms"] > FTM_CUTOFF_MS).sum()) == 0, f"{alt_id}: FTM entered after cutoff!"
            # The [08:00, 12:00) 4h bar still contains 1h of active trading; the first zero-vol 4h bar
            # closes at 16:00Z (and PIT forced flat fires by 2025-01-07T00:00Z, matching MATIC's +16h audit).
            ftm_exit_cap_ms = int(pd.Timestamp("2025-01-07T00:00:00Z").value // 10**6)
            assert int((ftm_tr["exit_ms"] > ftm_exit_cap_ms).sum()) == 0, (
                f"{alt_id}: FTM held past dead-tail forced-flat window! max={pd.to_datetime(int(ftm_tr['exit_ms'].max()), unit='ms', utc=True)}"
            )

        gross_on_notional = tr["gross_pnl_usdt"] / tr["notional_usdt"]
        be_bp = float((gross_on_notional.sum() / (2.0 * n_tr)) * 10_000.0)
        net_eq = tr["net_pct_on_equity"].to_numpy(dtype="float64")
        lbto_pct = float(np.sum(net_eq) - np.max(net_eq))
        wr_pct = float(np.mean(net_eq > 0.0) * 100.0)
        hold_stats = compute_max_continuous_leg_hold_h(tr)
        max_cont_hold = max(
            float(hold_stats["max_trade_hold_h"]),
            float(hold_stats["max_continuous_same_side_hold_h"]),
        )
        n_ftm_fills = len(ftm_tr)
    else:
        be_bp = None
        lbto_pct = 0.0
        wr_pct = 0.0
        max_cont_hold = 0.0
        n_ftm_fills = 0
        n_matic = 0

    feas = res_base.feasibility
    skip_rate_pct = 100.0 * feas["n_orders_skipped"] / max(1, feas["n_orders_submitted"])
    peak_gross_lev = float(hm_ev["gross_notional_usdt"].max() / ACCOUNT_EQUITY_USDT) if not hm_ev.empty else 0.0
    avg_gross_lev = float(hm_ev["gross_notional_usdt"].mean() / ACCOUNT_EQUITY_USDT) if not hm_ev.empty else 0.0
    peak_margin_pct = float(feas["peak_margin_usage_pct"] * 100.0)
    min_eq = float(hm_ev["equity_usdt"].min()) if not hm_ev.empty else ACCOUNT_EQUITY_USDT
    liq = bool(feas["liquidation_breached"])

    net_pct = float(diag["net_pct"] * 100.0)
    rdd = float(diag["R_over_DD"]) if diag["R_over_DD"] is not None else 0.0
    mdd_pct = float(diag["max_dd_pct"] * 100.0)
    s15_pct = float(d15["net_pct"] * 100.0)
    s20_pct = float(d20["net_pct"] * 100.0)
    s2x_pct = float(d2x["net_pct"] * 100.0)
    s20_2x_pct = float(d20_2x["net_pct"] * 100.0)
    coll_spread_pct = float(coll_2x2["relative_spread_pct"] * 100.0)

    # Binding gates from CANDIDATE_FREEZE_CONTRACT.json
    dd_cap = 45.0 if (is_c3 and rdd >= 1.5) else 40.0
    gates = {
        "net_pct_ge_0": net_pct >= 0.0,
        "r_over_dd_ge_0p5": rdd >= 0.50,
        "max_dd_le_cap": mdd_pct <= dd_cap,
        "stress_15bp_ge_0": s15_pct >= 0.0,
        "stress_2x_fund_ge_0": s2x_pct >= 0.0,
        "lbto_ge_0": (lbto_pct * 100.0) >= 0.0,
        "trades_ge_15": n_tr >= 15,
        "skip_rate_le_15pct": skip_rate_pct <= 15.0,
        "hold_le_504h": max_cont_hold <= 504.0 + 1e-6,
        "zero_liq": not liq,
        "peak_gross_lev_le_4x": peak_gross_lev <= 4.0 + 1e-6,
        "peak_margin_le_50pct": peak_margin_pct <= 50.0 + 1e-6,
        "min_equity_ge_200": min_eq >= 200.0,
        "coll_spread_le_2pct": coll_spread_pct <= 2.0 + 1e-6,
    }
    passed_all = bool(all(gates.values()))

    bundle = {
        "alt_id": alt_id,
        "passed_all_gates": passed_all,
        "failed_gates": [k for k, v in gates.items() if not v],
        "gates": gates,
        "dd_cap_applied_pct": dd_cap,
        "trades": n_tr,
        "win_rate_pct": round(wr_pct, 2),
        "net_pct": round(net_pct, 2),
        "net_R": round(float(diag["net_R"]), 2),
        "mtm_R_over_DD": round(rdd, 2),
        "mtm_net_over_DD": round(float(diag["net_over_dd"]), 2) if diag["net_over_dd"] is not None else None,
        "max_dd_pct": round(mdd_pct, 2),
        "worst_90d_dd_pct": round(float(diag["worst_90d_rolling_dd_pct"] * 100.0), 2),
        "sharpe_daily_ann": round(float(diag["sharpe_daily_ann"]), 2),
        "sortino_daily_ann": round(float(diag["sortino_daily_ann"]), 2),
        "be_bp_per_side": round(be_bp, 2) if be_bp is not None else None,
        "lbto_net_pct": round(lbto_pct * 100.0, 2),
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
        "matic_fills_2025": n_matic,
        "ftm_fills_2025": n_ftm_fills,
        "stress_15bp_net_pct": round(s15_pct, 2),
        "stress_20bp_net_pct": round(s20_pct, 2),
        "stress_2x_fund_net_pct": round(s2x_pct, 2),
        "stress_20bp_2x_fund_net_pct": round(s20_2x_pct, 2),
        "collision_2x2_spread_pct": round(coll_spread_pct, 3),
        "collision_2x2_delta_net_pct": round(float(coll_2x2["delta_net_pct"] * 100.0), 3),
        "oi_latency_60m": oi_60m,
    }
    hm_ev.to_parquet(OUT_DIR / f"{alt_id}_hourly_mtm_2025.parquet", index=False)
    if not tr.empty:
        tr.to_csv(OUT_DIR / f"{alt_id}_trades_2025.csv", index=False)
    return bundle, hm_ev


def _eval_c1_alt(
    alt_id: str,
    cfg: C1PolicyConfig,
    majors_raw: dict[str, dict[str, pd.DataFrame]],
    ledgers: dict[str, FundingLedger],
    breadth_1h: pd.DataFrame,
) -> tuple[dict[str, Any], pd.DataFrame]:
    bars_by_sym: dict[str, pd.DataFrame] = {}
    ints_list: list[pd.DataFrame] = []
    for sym in MAJORS:
        b1h, _st, ints = build_netted_intents_for_symbol(
            sym, majors_raw[sym]["perp_5m"], majors_raw[sym]["spot_5m"], majors_raw[sym]["prem_5m"],
            oi_5m=majors_raw[sym]["oi_5m"] if "T03" in cfg.sleeves else None,
            breadth_1h=breadth_1h if "T12" in cfg.sleeves else None,
            cfg=cfg, eval_start_ms=EVAL_START_MS, extra_oi_latency_ms=0,
        )
        bars_by_sym[sym] = b1h
        ints_list.append(ints)
    intents = pd.concat(ints_list, ignore_index=True) if ints_list else pd.DataFrame()
    kw = {
        "funding_by_symbol": {s: ledgers[s] for s in MAJORS},
        "account_equity_usdt": ACCOUNT_EQUITY_USDT,
        "base_notional_usdt": ACCOUNT_EQUITY_USDT,
        "max_hold_ms": 504 * HOUR_MS,
        "max_concurrent_legs": 3,
        "sizing_mode": "vol_target",
        "target_daily_vol_pct": cfg.target_daily_vol_pct,
        "vol_lookback_bars": 168,
        "vol_floor_pct": 0.002,
        "max_leg_leverage": cfg.max_leg_leverage,
        "max_gross_leverage": cfg.max_gross_leverage,
        "max_margin_leverage": 5.0,
        "feasible_500_mode": True,
        "symbol_filters": BINANCE_USDM_FILTERS,
    }
    r_base = simulate_l3_portfolio(bars_by_sym, intents, cost_bp_per_side=10.0, adverse_funding_mult=1.0, **kw)
    r_15 = simulate_l3_portfolio(bars_by_sym, intents, cost_bp_per_side=15.0, adverse_funding_mult=1.0, **kw)
    r_20 = simulate_l3_portfolio(bars_by_sym, intents, cost_bp_per_side=20.0, adverse_funding_mult=1.0, **kw)
    r_2x = simulate_l3_portfolio(bars_by_sym, intents, cost_bp_per_side=10.0, adverse_funding_mult=2.0, **kw)
    r_20_2x = simulate_l3_portfolio(bars_by_sym, intents, cost_bp_per_side=20.0, adverse_funding_mult=2.0, **kw)
    coll = run_collision_invariance_2x2(bars_by_sym, intents, tie_break_pair=("symbol_asc", "symbol_desc"), cost_bp_per_side=10.0, adverse_funding_mult=1.0, **kw)

    oi_60m = None
    if "T03" in cfg.sleeves:
        b_l, i_l = {}, []
        for sym in MAJORS:
            bl, _, il = build_netted_intents_for_symbol(
                sym, majors_raw[sym]["perp_5m"], majors_raw[sym]["spot_5m"], majors_raw[sym]["prem_5m"],
                oi_5m=majors_raw[sym]["oi_5m"],
                breadth_1h=breadth_1h if "T12" in cfg.sleeves else None,
                cfg=cfg, eval_start_ms=EVAL_START_MS, extra_oi_latency_ms=HOUR_MS,
            )
            b_l[sym] = bl
            i_l.append(il)
        r_lat = simulate_l3_portfolio(b_l, pd.concat(i_l, ignore_index=True), cost_bp_per_side=10.0, adverse_funding_mult=1.0, **kw)
        _, _, dl = _slice_eval_mtm(r_lat)
        oi_60m = {
            "trades": len(r_lat.trades),
            "net_pct": round(float(dl["net_pct"] * 100.0), 2),
            "mtm_R_over_DD": round(float(dl["R_over_DD"]), 2) if dl["R_over_DD"] is not None else None,
            "max_dd_pct": round(float(dl["max_dd_pct"] * 100.0), 2),
        }
    return _extract_metrics_bundle(alt_id, r_base, r_15, r_20, r_2x, r_20_2x, coll, oi_60m, is_c3=False)


def _eval_c2_alt(
    alt_id: str,
    cfg: C2PolicyConfig,
    majors_raw: dict[str, dict[str, pd.DataFrame]],
    ledgers: dict[str, FundingLedger],
    breadth_1h: pd.DataFrame,
) -> tuple[dict[str, Any], pd.DataFrame]:
    ohlcv_map = {s: majors_raw[s]["perp_5m"] for s in MAJORS}
    panels_ev, bars_ev = build_symbol_panels(
        ohlcv_map, breadth_df=breadth_1h, config=cfg,
        eval_start_ms=EVAL_START_MS, eval_end_ms=EVAL_END_MS,
    )
    intents = generate_intents(panels_ev, cfg)
    kw_base = build_simulator_kwargs(cfg, cost_bp_per_side=10.0, adverse_funding_mult=1.0, feasible_500_mode=True)
    kw_15 = build_simulator_kwargs(cfg, cost_bp_per_side=15.0, adverse_funding_mult=1.0, feasible_500_mode=True)
    kw_20 = build_simulator_kwargs(cfg, cost_bp_per_side=20.0, adverse_funding_mult=1.0, feasible_500_mode=True)
    kw_2x = build_simulator_kwargs(cfg, cost_bp_per_side=10.0, adverse_funding_mult=2.0, feasible_500_mode=True)
    kw_20_2x = build_simulator_kwargs(cfg, cost_bp_per_side=20.0, adverse_funding_mult=2.0, feasible_500_mode=True)
    led_m = {s: ledgers[s] for s in MAJORS}

    r_base = simulate_l3_portfolio(bars_ev, intents, funding_by_symbol=led_m, **kw_base)
    r_15 = simulate_l3_portfolio(bars_ev, intents, funding_by_symbol=led_m, **kw_15)
    r_20 = simulate_l3_portfolio(bars_ev, intents, funding_by_symbol=led_m, **kw_20)
    r_2x = simulate_l3_portfolio(bars_ev, intents, funding_by_symbol=led_m, **kw_2x)
    r_20_2x = simulate_l3_portfolio(bars_ev, intents, funding_by_symbol=led_m, **kw_20_2x)
    coll_kw = {k: v for k, v in kw_base.items() if k not in ("tie_break_mode", "intrabar_order")}
    coll = run_collision_invariance_2x2(bars_ev, intents, funding_by_symbol=led_m, tie_break_pair=("symbol_asc", "symbol_desc"), **coll_kw)
    return _extract_metrics_bundle(alt_id, r_base, r_15, r_20, r_2x, r_20_2x, coll, None, is_c3=False)


def _eval_c3_alt(
    alt_id: str,
    cfg: C3PolicyConfig,
    panel_4h: pd.DataFrame,
    bars_1h_all: dict[str, pd.DataFrame],
    ledgers_all: dict[str, FundingLedger],
) -> tuple[dict[str, Any], pd.DataFrame]:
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
    r_15 = simulate_l3_portfolio(bars_ev, intents, cost_bp_per_side=15.0, adverse_funding_mult=1.0, **kw)
    r_20 = simulate_l3_portfolio(bars_ev, intents, cost_bp_per_side=20.0, adverse_funding_mult=1.0, **kw)
    r_2x = simulate_l3_portfolio(bars_ev, intents, cost_bp_per_side=10.0, adverse_funding_mult=2.0, **kw)
    r_20_2x = simulate_l3_portfolio(bars_ev, intents, cost_bp_per_side=20.0, adverse_funding_mult=2.0, **kw)
    coll = run_collision_invariance_2x2(bars_ev, intents, tie_break_pair=("symbol_asc", "symbol_desc"), cost_bp_per_side=10.0, adverse_funding_mult=1.0, **kw)

    oi_60m = None
    if cfg.require_oi:
        cfg_lat = C3PolicyConfig(**{**{f: getattr(cfg, f) for f in cfg.__dataclass_fields__}, "use_oi_lag60m": True})
        int_lat = build_xs_mn_intents(
            panel_4h, cfg_lat, eval_start_ms=EVAL_START_MS, eval_end_ms=EVAL_END_MS - C3_BAR_MS, mats=mats
        )
        r_lat = simulate_l3_portfolio(bars_ev, int_lat, cost_bp_per_side=10.0, adverse_funding_mult=1.0, **kw)
        _, _, dl = _slice_eval_mtm(r_lat)
        oi_60m = {
            "trades": len(r_lat.trades),
            "net_pct": round(float(dl["net_pct"] * 100.0), 2),
            "mtm_R_over_DD": round(float(dl["R_over_DD"]), 2) if dl["R_over_DD"] is not None else None,
            "max_dd_pct": round(float(dl["max_dd_pct"] * 100.0), 2),
        }
    return _extract_metrics_bundle(alt_id, r_base, r_15, r_20, r_2x, r_20_2x, coll, oi_60m, is_c3=True)


def _select_family_winners(results: dict[str, dict[str, Any]]) -> dict[str, str | None]:
    # C1: highest MTM R/DD among passing; tie-break highest 20bp+2xF Net%, simpler sleeve count (T19/T21 > T20)
    c1_pass = [k for k in ("C1_T19", "C1_T21", "C1_T20") if results[k]["passed_all_gates"]]
    c1_win = (
        max(
            c1_pass,
            key=lambda k: (
                results[k]["mtm_R_over_DD"],
                results[k]["stress_20bp_2x_fund_net_pct"],
                1 if k in ("C1_T19", "C1_T21") else 0,
            ),
        )
        if c1_pass
        else None
    )
    # C2: highest MTM R/DD among passing (skip_rate<=10% preferred); tie-break lower skip & simpler T23
    c2_pass = [k for k in ("C2_T23", "C2_T24") if results[k]["passed_all_gates"]]
    c2_win = (
        max(
            c2_pass,
            key=lambda k: (
                1 if results[k]["skip_rate_pct"] <= 10.0 else 0,
                results[k]["mtm_R_over_DD"],
                -results[k]["skip_rate_pct"],
                1 if k == "C2_T23" else 0,
            ),
        )
        if c2_pass
        else None
    )
    # C3: highest MTM R/DD among passing; tie-break highest 20bp+2xF Net%
    c3_pass = [k for k in ("C3_T26", "C3_T28") if results[k]["passed_all_gates"]]
    c3_win = (
        max(
            c3_pass,
            key=lambda k: (results[k]["mtm_R_over_DD"], results[k]["stress_20bp_2x_fund_net_pct"]),
        )
        if c3_pass
        else None
    )
    return {"C1": c1_win, "C2": c2_win, "C3": c3_win}


def run_selection_2025() -> dict[str, Any]:
    t0 = time.monotonic()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    contract = verify_freeze_contract()
    majors_raw, bars_1h_all, ledgers_all, breadth_1h, panel_4h, data_audit = build_selection_universe_artifacts()

    # Keep cached artifacts in our owned output dir for zero-recompute auditability
    breadth_1h.to_parquet(OUT_DIR / "breadth_24sym_sel2025_1h.parquet", index=False)

    results: dict[str, dict[str, Any]] = {}
    mtm_map: dict[str, pd.DataFrame] = {}

    c1_cfgs = {
        "C1_T19": C1PolicyConfig(name="C1_T19_NET3_FLOW_BASIS_OI", sleeves=("T15", "T16", "T03")),
        "C1_T21": C1PolicyConfig(name="C1_T21_NET3_OIFREE", sleeves=("T15", "T12", "T16")),
        "C1_T20": C1PolicyConfig(name="C1_T20_NET4_FULL_ORTHO", sleeves=("T15", "T12", "T16", "T03")),
    }
    for aid, cfg in c1_cfgs.items():
        results[aid], mtm_map[aid] = _eval_c1_alt(aid, cfg, majors_raw, ledgers_all, breadth_1h)

    for aid, cfg in (("C2_T23", C2_CONFIG_T23), ("C2_T24", C2_CONFIG_T24)):
        results[aid], mtm_map[aid] = _eval_c2_alt(aid, cfg, majors_raw, ledgers_all, breadth_1h)

    for aid, cfg in (("C3_T26", C3_TRIAL_CONFIGS["T26"]), ("C3_T28", C3_TRIAL_CONFIGS["T28"])):
        results[aid], mtm_map[aid] = _eval_c3_alt(aid, cfg, panel_4h, bars_1h_all, ledgers_all)

    winners = _select_family_winners(results)

    # Pairwise daily MTM correlation across the 3 family winners (or top-ranked per family if CASH)
    corr_keys = [
        winners["C1"] or "C1_T19",
        winners["C2"] or "C2_T23",
        winners["C3"] or "C3_T26",
    ]
    daily_series = {}
    for k in corr_keys:
        hm = mtm_map[k]
        ts = pd.to_datetime(hm["close_ms"].to_numpy(dtype="int64"), unit="ms", utc=True)
        daily_series[k] = pd.Series(hm["bar_pct"].to_numpy(dtype="float64"), index=ts).resample("1D").sum()
    winner_corr = pd.DataFrame(daily_series).corr().round(3).to_dict()

    payload = {
        "schema_version": "1.0",
        "executed_utc": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "freeze_commit_sha": contract["freeze_commit_sha"],
        "tier": "selection",
        "eval_window_utc": "2025-01-01T00:00:00Z..2026-01-01T00:00:00Z",
        "warmup_window_utc": "2024-11-01T00:00:00Z..2025-01-01T00:00:00Z",
        "frozen_sha256_verified": True,
        "elapsed_s": round(time.monotonic() - t0, 2),
        "data_audit": data_audit,
        "family_winners": {k: (v if v is not None else "CASH") for k, v in winners.items()},
        "winner_daily_mtm_corr": winner_corr,
        "alternatives": results,
    }
    (OUT_DIR / "SELECTION_2025_RESULTS.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    _write_markdown(payload, OUT_DIR / "SELECTION_2025_REPORT.md")
    return payload


def _write_markdown(data: dict[str, Any], path: Path) -> None:
    w = data["family_winners"]
    lines = [
        "# Step 4 Single-Pass Selection (2025) Report",
        "",
        f"- **Freeze Commit**: `{data['freeze_commit_sha']}` (SHA-256 of all 5 frozen files verified = `True`)",
        f"- **Window**: `{data['eval_window_utc']}` (warmup `{data['warmup_window_utc']}` from `tier='discovery'`)",
        (
            f"- **Data Audit**: `HYPEUSDT` excluded; `MATIC` 2025 tradable={data['data_audit']['matic_tradable_hours_2025']}h/{data['data_audit']['matic_tradable_4h_2025']}x4h; "
            f"`FTM` last tradable 1h=`{data['data_audit']['ftm_last_tradable_1h_utc']}` / 4h=`{data['data_audit']['ftm_last_tradable_4h_utc']}`; "
            f"`SOL` 2025 funding intervals=`{data['data_audit']['sol_funding_intervals_2025']}`, stale=`{data['data_audit']['sol_funding_mark_stale_count']}`."
        ),
        f"- **Family Winners**: `C1={w['C1']}`, `C2={w['C2']}`, `C3={w['C3']}`.",
        "",
        "## Scoreboard ($500 Binance USD-M Perp Feasible Mode)",
        "",
        "| Alt | Verdict | Tr | Net% | NetR | R/DD | MDD% | W90d% | ShD | BEbp | LBTO% | Skip% | PkLev/Mgn | MinEq | HoldH | 15bp/20bp/2xF/20+2x | 2x2% | OI+60m | Failed Gates |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for aid in ("C1_T19", "C1_T21", "C1_T20", "C2_T23", "C2_T24", "C3_T26", "C3_T28"):
        r = data["alternatives"][aid]
        oi = r["oi_latency_60m"]
        oi_str = f"{oi['net_pct']:+.1f}% ({oi['mtm_R_over_DD']})" if oi else "n/a"
        fg = ",".join(r["failed_gates"]) if r["failed_gates"] else "NONE"
        verd = "PASS" if r["passed_all_gates"] else "FAIL"
        lines.append(
            f"| **{aid}** | **{verd}** | {r['trades']} | {r['net_pct']:+.2f}% | {r['net_R']:+.2f} | "
            f"{r['mtm_R_over_DD']:.2f} | {r['max_dd_pct']:.2f}% | {r['worst_90d_dd_pct']:.2f}% | "
            f"{r['sharpe_daily_ann']:.2f} | {r['be_bp_per_side']} | {r['lbto_net_pct']:+.2f}% | "
            f"{r['skip_rate_pct']:.2f}% | {r['peak_gross_lev']:.2f}x/{r['peak_margin_pct']:.1f}% | "
            f"${r['min_equity_usdt']:.1f} | {r['max_continuous_hold_h']:.1f}h | "
            f"{r['stress_15bp_net_pct']:+.1f}/{r['stress_20bp_net_pct']:+.1f}/{r['stress_2x_fund_net_pct']:+.1f}/{r['stress_20bp_2x_fund_net_pct']:+.1f}% | "
            f"{r['collision_2x2_spread_pct']:.2f}% | {oi_str} | `{fg}` |"
        )
    lines.extend(["", "## Pairwise Daily MTM Correlation (Family Winners)", ""])
    ck = list(data["winner_daily_mtm_corr"].keys())
    lines.append("| | " + " | ".join(ck) + " |")
    lines.append("|---|" + "|".join("---:" for _ in ck) + "|")
    for k1 in ck:
        lines.append(f"| **{k1}** | " + " | ".join(f"{data['winner_daily_mtm_corr'][k1][k2]:.3f}" for k2 in ck) + " |")
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    res = run_selection_2025()
    print(f"=== SELECTION 2025 DONE ({res['elapsed_s']}s) | WINNERS: {res['family_winners']} ===")
    for aid, r in res["alternatives"].items():
        v = "PASS" if r["passed_all_gates"] else "FAIL"
        print(
            f"  {aid:6s} [{v}] tr={r['trades']:3d} net={r['net_pct']:+6.2f}% R={r['net_R']:+6.2f} "
            f"R/DD={r['mtm_R_over_DD']:5.2f} MDD={r['max_dd_pct']:5.2f}% ShD={r['sharpe_daily_ann']:+5.2f} "
            f"BE={r['be_bp_per_side']} LBTO={r['lbto_net_pct']:+6.2f}% skip={r['skip_rate_pct']:4.1f}% "
            f"15/20/2x/20+2x={r['stress_15bp_net_pct']:+.1f}/{r['stress_20bp_net_pct']:+.1f}/{r['stress_2x_fund_net_pct']:+.1f}/{r['stress_20bp_2x_fund_net_pct']:+.1f}% "
            f"coll={r['collision_2x2_spread_pct']:.2f}% liq={r['liquidation_breached']} fail={r['failed_gates']}"
        )
    print("\nWinner daily MTM corr:", res["winner_daily_mtm_corr"])
    sys.exit(0)
