"""Multi-sleeve hourly MTM L3 portfolio simulator, collision invariance, and stress suites."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import numpy as np
import pandas as pd

from ..eval_harness import (
    DEFAULT_COST_BP_PER_SIDE,
    HOUR_MS,
    MAX_HOLD_MS,
    FundingLedger,
    _compute_causal_daily_vol,
    _prepare_bars,
)
from .filters import _floor_to_step
from .metrics import compute_mtm_diagnostics
from .models import (
    BINANCE_USDM_FILTERS,
    DEFAULT_ACCOUNT_EQUITY_USDT,
    DEFAULT_ALT_FILTER,
    DEFAULT_COST_STRESS_BPS,
    DEFAULT_MAX_CONCURRENT_LEGS,
    IntrabarOrder,
    L3SimulationResult,
    SizingMode,
    SymbolFilter,
    TieBreakMode,
)


def _prepare_ohlc_bars(bars_df: pd.DataFrame) -> pd.DataFrame:
    b = _prepare_bars(bars_df)
    if "high" in b.columns:
        b["high"] = pd.to_numeric(b["high"], errors="raise").astype("float64")
    else:
        b["high"] = np.maximum(b["open"], b["close"])
    if "low" in b.columns:
        b["low"] = pd.to_numeric(b["low"], errors="raise").astype("float64")
    else:
        b["low"] = np.minimum(b["open"], b["close"])
    return b


def signals_to_intents(
    sleeve: str,
    symbol: str,
    signals_df: pd.DataFrame,
    *,
    bars_df: pd.DataFrame | None = None,
    decision_col: str = "decision_ms",
    signal_col: str = "signal",
    hold_bars: int | None = None,
    max_hold_ms: int = MAX_HOLD_MS,
    exit_on_flat: bool = True,
    exit_on_flip: bool = True,
    raw_weight: float = 1.0,
    priority: float = 0.0,
    stop_loss_pct: float | None = None,
    take_profit_pct: float | None = None,
    trailing_stop_pct: float | None = None,
) -> pd.DataFrame:
    """Convert `(decision_ms, signal)` rows into L3 trade intents (causal, k+1 open ready)."""
    cols = [
        "intent_id",
        "sleeve",
        "symbol",
        "decision_ms",
        "exit_decision_ms",
        "side",
        "raw_weight",
        "priority",
        "stop_loss_pct",
        "take_profit_pct",
        "trailing_stop_pct",
    ]
    if signals_df.empty:
        return pd.DataFrame(columns=cols)
    if decision_col not in signals_df.columns or signal_col not in signals_df.columns:
        raise ValueError(f"signals_df requires '{decision_col}' and '{signal_col}'")

    s = signals_df[[decision_col, signal_col]].copy()
    s[decision_col] = pd.to_numeric(s[decision_col], errors="raise").astype("int64")
    s["sig"] = np.sign(pd.to_numeric(s[signal_col], errors="coerce").fillna(0.0)).astype("int64")
    s = (
        s.sort_values(decision_col, kind="mergesort")
        .drop_duplicates(subset=[decision_col], keep="last")
        .reset_index(drop=True)
    )

    bar_ms = HOUR_MS
    if bars_df is not None and len(bars_df) > 1:
        oms = np.sort(pd.to_numeric(bars_df["open_ms"], errors="raise").to_numpy(dtype="int64"))
        bar_ms = int(np.median(np.diff(oms)))

    eff_hold_ms = int(max_hold_ms)
    if hold_bars is not None:
        eff_hold_ms = min(eff_hold_ms, int(hold_bars) * bar_ms)

    rows: list[dict[str, Any]] = []
    active_side = 0
    active_entry_dec = -1
    idx = 0

    def _emit(entry_dec: int, exit_dec: int | None, side: int) -> None:
        nonlocal idx
        rows.append(
            {
                "intent_id": f"{sleeve}:{symbol}:{idx}",
                "sleeve": sleeve,
                "symbol": symbol,
                "decision_ms": int(entry_dec),
                "exit_decision_ms": np.nan if exit_dec is None else int(exit_dec),
                "side": int(side),
                "raw_weight": float(raw_weight),
                "priority": float(priority),
                "stop_loss_pct": np.nan if stop_loss_pct is None else float(stop_loss_pct),
                "take_profit_pct": np.nan if take_profit_pct is None else float(take_profit_pct),
                "trailing_stop_pct": np.nan if trailing_stop_pct is None else float(trailing_stop_pct),
            }
        )
        idx += 1

    for row in s.itertuples(index=False):
        dec = int(getattr(row, decision_col))
        sig = int(row.sig)
        if active_side != 0 and dec >= active_entry_dec + eff_hold_ms:
            _emit(active_entry_dec, active_entry_dec + eff_hold_ms, active_side)
            active_side = 0

        if active_side == 0:
            if sig != 0:
                active_side = sig
                active_entry_dec = dec
        elif sig == 0 and exit_on_flat:
            _emit(active_entry_dec, dec, active_side)
            active_side = 0
        elif sig == -active_side and exit_on_flip:
            _emit(active_entry_dec, dec, active_side)
            active_side = sig
            active_entry_dec = dec

    if active_side != 0:
        _emit(active_entry_dec, active_entry_dec + eff_hold_ms, active_side)
    return pd.DataFrame(rows, columns=cols)


def _check_intrabar_triggers(
    *,
    ep: float,
    side: int,
    b_high: float,
    b_low: float,
    peak_ref: float,
    sl_pct: float | None,
    tp_pct: float | None,
    tr_pct: float | None,
) -> tuple[float | None, str | None, float | None, str | None]:
    stop_px: float | None = None
    stop_lbl: str | None = None
    tp_px: float | None = None
    tp_lbl: str | None = None
    candidates_stop: list[tuple[float, str]] = []
    if sl_pct is not None:
        raw_sl = ep * (1.0 - sl_pct) if side == 1 else ep * (1.0 + sl_pct)
        candidates_stop.append((raw_sl, "stop_loss"))
    if tr_pct is not None:
        raw_tr = peak_ref * (1.0 - tr_pct) if side == 1 else peak_ref * (1.0 + tr_pct)
        candidates_stop.append((raw_tr, "trailing_stop"))
    if candidates_stop:
        pick = (
            max(candidates_stop, key=lambda x: x[0])
            if side == 1
            else min(candidates_stop, key=lambda x: x[0])
        )
        if (side == 1 and b_low <= pick[0]) or (side == -1 and b_high >= pick[0]):
            stop_px, stop_lbl = pick
    if tp_pct is not None:
        raw_tp = ep * (1.0 + tp_pct) if side == 1 else ep * (1.0 - tp_pct)
        if (side == 1 and b_high >= raw_tp) or (side == -1 and b_low <= raw_tp):
            tp_px, tp_lbl = raw_tp, "take_profit"
    return stop_px, stop_lbl, tp_px, tp_lbl


def _to_ledger(obj: FundingLedger | pd.DataFrame | None) -> FundingLedger | None:
    if obj is None:
        return None
    return obj if isinstance(obj, FundingLedger) else FundingLedger(obj)


def _sort_tie_break(cands: list[dict[str, Any]], mode: TieBreakMode) -> list[dict[str, Any]]:
    if mode == "priority_desc":
        return sorted(cands, key=lambda c: (-c["priority"], c["sleeve"], c["symbol"], c["intent_id"]))
    if mode == "priority_asc":
        return sorted(cands, key=lambda c: (c["priority"], c["sleeve"], c["symbol"], c["intent_id"]))
    if mode == "symbol_asc":
        return sorted(cands, key=lambda c: (c["symbol"], -c["priority"], c["sleeve"], c["intent_id"]))
    if mode == "symbol_desc":
        return sorted(
            cands, key=lambda c: (c["symbol"], c["priority"], c["sleeve"], c["intent_id"]), reverse=True
        )
    if mode == "sleeve_asc":
        return sorted(cands, key=lambda c: (c["sleeve"], -c["priority"], c["symbol"], c["intent_id"]))
    if mode == "sleeve_desc":
        return sorted(
            cands, key=lambda c: (c["sleeve"], c["priority"], c["symbol"], c["intent_id"]), reverse=True
        )
    raise ValueError(f"Unknown tie_break_mode: {mode!r}")


def simulate_l3_portfolio(
    bars_by_symbol: dict[str, pd.DataFrame],
    intents_df: pd.DataFrame,
    *,
    funding_by_symbol: dict[str, FundingLedger | pd.DataFrame] | None = None,
    account_equity_usdt: float = DEFAULT_ACCOUNT_EQUITY_USDT,
    base_notional_usdt: float | None = None,
    cost_bp_per_side: float = DEFAULT_COST_BP_PER_SIDE,
    adverse_funding_mult: float = 1.0,
    max_hold_ms: int = MAX_HOLD_MS,
    max_concurrent_legs: int = DEFAULT_MAX_CONCURRENT_LEGS,
    tie_break_mode: TieBreakMode = "priority_desc",
    intrabar_order: IntrabarOrder = "adverse_first",
    sizing_mode: SizingMode = "fixed_notional",
    target_daily_vol_pct: float = 0.02,
    raw_risk_pct: float = 0.01,
    vol_lookback_bars: int = 168,
    vol_floor_pct: float = 0.002,
    max_leg_leverage: float = 1.0,
    max_gross_leverage: float = 2.0,
    max_margin_leverage: float = 5.0,
    feasible_500_mode: bool = False,
    symbol_filters: dict[str, SymbolFilter] | None = None,
    allow_same_sleeve_symbol_overlap: bool = False,
    stop_loss_pct: float | None = None,
    take_profit_pct: float | None = None,
    trailing_stop_pct: float | None = None,
) -> L3SimulationResult:
    """Run causal multi-sleeve hourly MTM portfolio simulation with exact funding & costs."""
    if max_hold_ms > MAX_HOLD_MS:
        raise ValueError(f"max_hold_ms={max_hold_ms} exceeds hard 21d cap ({MAX_HOLD_MS})")
    if max_concurrent_legs < 1:
        raise ValueError("max_concurrent_legs must be >= 1")
    if account_equity_usdt <= 0.0:
        raise ValueError("account_equity_usdt must be > 0")

    eq_base = float(account_equity_usdt)
    base_notional = eq_base if base_notional_usdt is None else float(base_notional_usdt)
    cost_rate = float(cost_bp_per_side) / 10_000.0
    filters = BINANCE_USDM_FILTERS if symbol_filters is None else symbol_filters

    # Prepare bar arrays and strictly causal trailing daily vol per symbol.
    sym_data: dict[str, dict[str, Any]] = {}
    grid_parts: list[np.ndarray] = []
    for sym, raw_b in bars_by_symbol.items():
        b = _prepare_ohlc_bars(raw_b)
        if b.empty:
            continue
        oms = b["open_ms"].to_numpy(dtype="int64")
        cms = b["close_ms"].to_numpy(dtype="int64")
        opn = b["open"].to_numpy(dtype="float64")
        hig = b["high"].to_numpy(dtype="float64")
        low = b["low"].to_numpy(dtype="float64")
        cls = b["close"].to_numpy(dtype="float64")
        vol = _compute_causal_daily_vol(
            cls, oms, lookback_bars=vol_lookback_bars, vol_floor_pct=vol_floor_pct
        )
        sym_data[sym] = {
            "open_ms": oms,
            "close_ms": cms,
            "open": opn,
            "high": hig,
            "low": low,
            "close": cls,
            "vol": vol,
            "ts_to_idx": {int(t): i for i, t in enumerate(oms)},
        }
        grid_parts.append(oms)

    ledgers: dict[str, FundingLedger] = {}
    if funding_by_symbol is not None:
        for sym, obj in funding_by_symbol.items():
            led = _to_ledger(obj)
            if led is not None:
                ledgers[sym] = led

    if not grid_parts or intents_df.empty:
        empty_t = pd.DataFrame()
        empty_h = pd.DataFrame()
        empty_s = pd.DataFrame()
        empty_sk = pd.DataFrame()
        return L3SimulationResult(
            trades=empty_t,
            hourly_mtm=empty_h,
            sleeve_mtm=empty_s,
            skipped_orders=empty_sk,
            metrics=compute_mtm_diagnostics(empty_h, empty_s, account_equity_usdt=eq_base),
            feasibility={
                "feasible_500_mode": bool(feasible_500_mode),
                "account_equity_usdt": eq_base,
                "n_orders_submitted": 0,
                "n_orders_filled": 0,
                "n_orders_skipped": 0,
                "n_orders_clipped": 0,
                "skip_reasons": {},
                "peak_concurrent_legs": 0,
                "peak_gross_notional_usdt": 0.0,
                "peak_gross_leverage": 0.0,
                "peak_mtm_gross_leverage": 0.0,
                "peak_init_margin_usdt": 0.0,
                "peak_margin_usage_pct": 0.0,
                "min_equity_usdt": eq_base,
                "min_maint_margin_buffer_usdt": eq_base,
                "liquidation_breached": False,
            },
        )

    grid_open_ms = np.unique(np.concatenate(grid_parts))
    sleeves = sorted(intents_df["sleeve"].astype(str).unique().tolist())

    # Index intents by their exact k+1 open fill timestamp (`open_ms >= decision_ms`).
    required_cols = {"sleeve", "symbol", "decision_ms", "side"}
    missing = required_cols - set(intents_df.columns)
    if missing:
        raise ValueError(f"intents_df missing required columns: {sorted(missing)}")

    pending_by_open: dict[int, list[dict[str, Any]]] = {}
    skipped_records: list[dict[str, Any]] = []
    n_submitted = len(intents_df)

    for pos, row in enumerate(intents_df.itertuples(index=False)):
        sym = str(row.symbol)
        slv = str(row.sleeve)
        dec_ms = int(row.decision_ms)
        side = int(np.sign(float(row.side)))
        if side == 0 or sym not in sym_data:
            skipped_records.append(
                {"sleeve": slv, "symbol": sym, "decision_ms": dec_ms, "reason": "invalid_or_missing_symbol"}
            )
            continue
        oms = sym_data[sym]["open_ms"]
        fill_idx = int(np.searchsorted(oms, dec_ms, side="left"))
        if fill_idx >= len(oms):
            skipped_records.append(
                {"sleeve": slv, "symbol": sym, "decision_ms": dec_ms, "reason": "past_end_of_data"}
            )
            continue
        fill_open_ms = int(oms[fill_idx])
        assert fill_open_ms >= dec_ms, "Causal fill violated: fill_open_ms < decision_ms"

        raw_exit_dec = getattr(row, "exit_decision_ms", np.nan)
        planned_exit_ms = fill_open_ms + int(max_hold_ms)
        if pd.notna(raw_exit_dec):
            ex_dec = int(raw_exit_dec)
            ex_idx = int(np.searchsorted(oms, ex_dec, side="left"))
            if ex_idx < len(oms):
                planned_exit_ms = min(planned_exit_ms, int(oms[ex_idx]))
            else:
                planned_exit_ms = min(planned_exit_ms, int(sym_data[sym]["close_ms"][-1]))
        if planned_exit_ms <= fill_open_ms:
            planned_exit_ms = fill_open_ms + (
                int(sym_data[sym]["close_ms"][fill_idx] - fill_open_ms)
            )

        def _opt_float(row_obj: Any, attr: str, default: float | None) -> float | None:
            val = getattr(row_obj, attr, np.nan)
            if pd.notna(val):
                fval = float(val)
                return fval if fval > 0.0 else None
            return default

        ev_raw = getattr(row, "entry_vol_pct", np.nan)
        intent = {
            "intent_id": str(getattr(row, "intent_id", f"{slv}:{sym}:{pos}")),
            "sleeve": slv,
            "symbol": sym,
            "decision_ms": dec_ms,
            "fill_open_ms": fill_open_ms,
            "planned_exit_ms": int(planned_exit_ms),
            "side": side,
            "raw_weight": float(getattr(row, "raw_weight", 1.0)),
            "priority": float(getattr(row, "priority", 0.0)),
            "entry_vol_pct": float(ev_raw) if pd.notna(ev_raw) and float(ev_raw) > 0.0 else None,
            "stop_loss_pct": _opt_float(row, "stop_loss_pct", stop_loss_pct),
            "take_profit_pct": _opt_float(row, "take_profit_pct", take_profit_pct),
            "trailing_stop_pct": _opt_float(row, "trailing_stop_pct", trailing_stop_pct),
        }
        pending_by_open.setdefault(fill_open_ms, []).append(intent)

    # Simulation state.
    active: list[dict[str, Any]] = []
    closed_trades: list[dict[str, Any]] = []
    n_filled = 0
    n_clipped = 0

    n_grid = len(grid_open_ms)
    mtm_close_ms = np.empty(n_grid, dtype="int64")
    mtm_bar_pnl = np.zeros(n_grid, dtype="float64")
    mtm_bar_r = np.zeros(n_grid, dtype="float64")
    mtm_gross_notional = np.zeros(n_grid, dtype="float64")
    mtm_concurrent = np.zeros(n_grid, dtype="int32")
    mtm_init_margin = np.zeros(n_grid, dtype="float64")
    mtm_maint_margin = np.zeros(n_grid, dtype="float64")
    sleeve_pnl_mat = np.zeros((n_grid, len(sleeves)), dtype="float64")
    slv_to_col = {s: i for i, s in enumerate(sleeves)}

    def _funding_for(sym: str, side: int, start_ms: int, end_ms: int, entry_px: float, notional: float) -> float:
        led = ledgers.get(sym)
        if led is None or end_ms <= start_ms:
            return 0.0
        cf_pct, _, _ = led.cashflow(
            side=side,
            entry_ms=start_ms,
            exit_ms=end_ms,
            entry_price=entry_px,
            adverse_funding_mult=adverse_funding_mult,
        )
        return float(cf_pct * notional)

    def _finalize_trade(pos_obj: dict[str, Any], exit_ms: int, exit_px: float, reason: str, step_idx: int) -> None:
        hold_ms = int(exit_ms - pos_obj["entry_ms"])
        assert hold_ms <= max_hold_ms, f"Hold cap exceeded: {hold_ms / HOUR_MS:.2f}h"
        price_pnl = float(pos_obj["side"] * pos_obj["qty"] * (exit_px - pos_obj["entry_price"]))
        gross_pnl = price_pnl + float(pos_obj["cum_funding_usdt"])
        total_cost = float(pos_obj["entry_cost_usdt"] + pos_obj["exit_cost_usdt"])
        net_pnl = gross_pnl - total_cost
        unit_risk_usdt = float(pos_obj["unit_risk_usdt"])
        closed_trades.append(
            {
                "intent_id": pos_obj["intent_id"],
                "sleeve": pos_obj["sleeve"],
                "symbol": pos_obj["symbol"],
                "decision_ms": int(pos_obj["decision_ms"]),
                "entry_ms": int(pos_obj["entry_ms"]),
                "exit_ms": int(exit_ms),
                "side": int(pos_obj["side"]),
                "qty": float(pos_obj["qty"]),
                "notional_usdt": float(pos_obj["notional_usdt"]),
                "clipped": bool(pos_obj["clipped"]),
                "entry_price": float(pos_obj["entry_price"]),
                "exit_price": float(exit_px),
                "hold_h": float(hold_ms / HOUR_MS),
                "entry_vol_pct": float(pos_obj["entry_vol_pct"]),
                "unit_risk_usdt": unit_risk_usdt,
                "price_pnl_usdt": price_pnl,
                "funding_usdt": float(pos_obj["cum_funding_usdt"]),
                "cost_usdt": total_cost,
                "gross_pnl_usdt": gross_pnl,
                "net_pnl_usdt": net_pnl,
                "net_pct_on_notional": net_pnl / float(pos_obj["notional_usdt"]),
                "net_pct_on_equity": net_pnl / eq_base,
                "net_R": net_pnl / unit_risk_usdt if unit_risk_usdt > 0.0 else 0.0,
                "exit_reason": reason,
                "exit_grid_idx": int(step_idx),
            }
        )

    def _compute_size(intent: dict[str, Any], entry_vol: float) -> float:
        w = max(0.0, float(intent["raw_weight"]))
        cap = float(max_leg_leverage) * base_notional
        if sizing_mode == "fixed_notional":
            return min(cap, base_notional * w)
        if sizing_mode == "vol_target":
            denom = max(entry_vol, float(vol_floor_pct))
            return min(cap, base_notional * w * (float(target_daily_vol_pct) / denom))
        if sizing_mode == "fixed_risk_pct":
            stop = intent["stop_loss_pct"]
            denom = max(float(stop) if stop is not None else entry_vol, float(vol_floor_pct))
            return min(cap, base_notional * float(raw_risk_pct) * w / denom)
        raise ValueError(f"Unknown sizing_mode: {sizing_mode!r}")

    for t_idx, t_open in enumerate(grid_open_ms):
        t_open_i = int(t_open)
        bar_close_guess = t_open_i + HOUR_MS
        bar_pnl = 0.0
        bar_r = 0.0

        # 1) Exits at bar open (planned exit or 21d hard cap).
        still_open: list[dict[str, Any]] = []
        for pos_obj in active:
            sym = pos_obj["symbol"]
            sd = sym_data[sym]
            b_idx = sd["ts_to_idx"].get(t_open_i)
            cap_ms = pos_obj["entry_ms"] + int(max_hold_ms)
            if b_idx is not None and t_open_i >= min(pos_obj["planned_exit_ms"], cap_ms):
                ex_px = float(sd["open"][b_idx])
                ex_ms = t_open_i
                d_px = float(pos_obj["side"] * pos_obj["qty"] * (ex_px - pos_obj["last_mark_price"]))
                d_fund = _funding_for(
                    sym, pos_obj["side"], pos_obj["last_mark_ms"], ex_ms,
                    pos_obj["entry_price"], pos_obj["notional_usdt"],
                )
                ex_cost = float(pos_obj["notional_usdt"] * cost_rate)
                pos_obj["cum_funding_usdt"] += d_fund
                pos_obj["exit_cost_usdt"] = ex_cost
                delta = d_px + d_fund - ex_cost
                bar_pnl += delta
                bar_r += delta / pos_obj["unit_risk_usdt"]
                sleeve_pnl_mat[t_idx, slv_to_col[pos_obj["sleeve"]]] += delta
                reason = "max_hold" if t_open_i >= cap_ms else "planned_exit"
                _finalize_trade(pos_obj, ex_ms, ex_px, reason, t_idx)
            else:
                still_open.append(pos_obj)
        active = still_open

        # 2) Entries at bar open (k+1 open fill, deterministic tie-breaking).
        cands = pending_by_open.get(t_open_i)
        if cands:
            for intent in _sort_tie_break(cands, tie_break_mode):
                sym = intent["symbol"]
                slv = intent["sleeve"]
                if not allow_same_sleeve_symbol_overlap and any(
                    p["sleeve"] == slv and p["symbol"] == sym for p in active
                ):
                    skipped_records.append(
                        {"sleeve": slv, "symbol": sym, "decision_ms": intent["decision_ms"], "reason": "duplicate_open"}
                    )
                    continue
                if len(active) >= max_concurrent_legs:
                    skipped_records.append(
                        {"sleeve": slv, "symbol": sym, "decision_ms": intent["decision_ms"], "reason": "max_concurrent_legs"}
                    )
                    continue
                sd = sym_data[sym]
                b_idx = sd["ts_to_idx"][t_open_i]
                entry_px = float(sd["open"][b_idx])
                entry_vol = (
                    intent["entry_vol_pct"]
                    if intent["entry_vol_pct"] is not None
                    else float(sd["vol"][b_idx])
                )
                target_notional = _compute_size(intent, entry_vol)
                if target_notional <= 0.0:
                    skipped_records.append(
                        {"sleeve": slv, "symbol": sym, "decision_ms": intent["decision_ms"], "reason": "zero_size"}
                    )
                    continue

                clipped = False
                active_gross = sum(float(p["qty"] * p["last_mark_price"]) for p in active)
                headroom = float(max_gross_leverage) * eq_base - active_gross
                if headroom <= 0.0:
                    skipped_records.append(
                        {"sleeve": slv, "symbol": sym, "decision_ms": intent["decision_ms"], "reason": "max_gross_leverage"}
                    )
                    continue
                if target_notional > headroom:
                    target_notional = headroom
                    clipped = True

                flt = filters.get(sym, DEFAULT_ALT_FILTER)
                if feasible_500_mode:
                    raw_qty = target_notional / entry_px
                    qty = _floor_to_step(raw_qty, flt.step_size)
                    notional = qty * entry_px
                    if qty <= 0.0 or notional < flt.min_notional:
                        skipped_records.append(
                            {
                                "sleeve": slv,
                                "symbol": sym,
                                "decision_ms": intent["decision_ms"],
                                "reason": "below_min_notional",
                                "target_notional_usdt": target_notional,
                                "rounded_notional_usdt": notional,
                                "min_notional_usdt": flt.min_notional,
                            }
                        )
                        continue
                    if notional < target_notional * (1.0 - 1e-6):
                        clipped = True
                else:
                    qty = target_notional / entry_px
                    notional = target_notional

                if clipped:
                    n_clipped += 1
                en_cost = float(notional * cost_rate)
                unit_risk_usdt = max(notional * entry_vol, eq_base * float(vol_floor_pct) * 0.1)
                bar_pnl -= en_cost
                bar_r -= en_cost / unit_risk_usdt
                sleeve_pnl_mat[t_idx, slv_to_col[slv]] -= en_cost
                n_filled += 1
                active.append(
                    {
                        "intent_id": intent["intent_id"],
                        "sleeve": slv,
                        "symbol": sym,
                        "decision_ms": intent["decision_ms"],
                        "entry_ms": t_open_i,
                        "planned_exit_ms": intent["planned_exit_ms"],
                        "side": intent["side"],
                        "qty": qty,
                        "notional_usdt": notional,
                        "clipped": clipped,
                        "entry_price": entry_px,
                        "last_mark_price": entry_px,
                        "last_mark_ms": t_open_i,
                        "peak_fav_price": entry_px,
                        "entry_vol_pct": entry_vol,
                        "unit_risk_usdt": unit_risk_usdt,
                        "entry_cost_usdt": en_cost,
                        "exit_cost_usdt": 0.0,
                        "cum_funding_usdt": 0.0,
                        "maint_margin_rate": flt.maint_margin_rate,
                        "stop_loss_pct": intent["stop_loss_pct"],
                        "take_profit_pct": intent["take_profit_pct"],
                        "trailing_stop_pct": intent["trailing_stop_pct"],
                    }
                )

        # 3) Intrabar stop/target/trailing checks & 4) end-of-bar MTM.
        survivors: list[dict[str, Any]] = []
        gross_end = 0.0
        maint_end = 0.0
        for pos_obj in active:
            sym = pos_obj["symbol"]
            sd = sym_data[sym]
            b_idx = sd["ts_to_idx"].get(t_open_i)
            if b_idx is None:
                # Symbol missing on this grid timestamp: carry last mark flat.
                cur_notional = float(pos_obj["qty"] * pos_obj["last_mark_price"])
                gross_end += cur_notional
                maint_end += cur_notional * pos_obj["maint_margin_rate"]
                survivors.append(pos_obj)
                continue

            b_close_ms = int(sd["close_ms"][b_idx])
            bar_close_guess = b_close_ms
            b_high = float(sd["high"][b_idx])
            b_low = float(sd["low"][b_idx])
            b_close = float(sd["close"][b_idx])
            side = pos_obj["side"]
            ep = pos_obj["entry_price"]

            sl_pct = pos_obj["stop_loss_pct"]
            tp_pct = pos_obj["take_profit_pct"]
            tr_pct = pos_obj["trailing_stop_pct"]

            fav_ext = b_high if side == 1 else b_low
            if intrabar_order == "adverse_first":
                stop_px, stop_lbl, tp_px, tp_lbl = _check_intrabar_triggers(
                    ep=ep, side=side, b_high=b_high, b_low=b_low,
                    peak_ref=pos_obj["peak_fav_price"],
                    sl_pct=sl_pct, tp_pct=tp_pct, tr_pct=tr_pct,
                )
                trig_px, trig_lbl = (stop_px, stop_lbl) if stop_px is not None else (tp_px, tp_lbl)
                pos_obj["peak_fav_price"] = max(pos_obj["peak_fav_price"], fav_ext) if side == 1 else min(pos_obj["peak_fav_price"], fav_ext)
            elif intrabar_order == "favorable_first":
                new_peak = max(pos_obj["peak_fav_price"], fav_ext) if side == 1 else min(pos_obj["peak_fav_price"], fav_ext)
                stop_px, stop_lbl, tp_px, tp_lbl = _check_intrabar_triggers(
                    ep=ep, side=side, b_high=b_high, b_low=b_low,
                    peak_ref=new_peak,
                    sl_pct=sl_pct, tp_pct=tp_pct, tr_pct=tr_pct,
                )
                trig_px, trig_lbl = (tp_px, tp_lbl) if tp_px is not None else (stop_px, stop_lbl)
                pos_obj["peak_fav_price"] = new_peak
            else:
                raise ValueError(f"Unknown intrabar_order: {intrabar_order!r}")

            if trig_px is not None and trig_lbl is not None:
                ex_ms = t_open_i + max(1, (b_close_ms - t_open_i) // 2)
                d_px = float(side * pos_obj["qty"] * (trig_px - pos_obj["last_mark_price"]))
                d_fund = _funding_for(
                    sym, side, pos_obj["last_mark_ms"], ex_ms, ep, pos_obj["notional_usdt"]
                )
                ex_cost = float(pos_obj["notional_usdt"] * cost_rate)
                pos_obj["cum_funding_usdt"] += d_fund
                pos_obj["exit_cost_usdt"] = ex_cost
                delta = d_px + d_fund - ex_cost
                bar_pnl += delta
                bar_r += delta / pos_obj["unit_risk_usdt"]
                sleeve_pnl_mat[t_idx, slv_to_col[pos_obj["sleeve"]]] += delta
                _finalize_trade(pos_obj, ex_ms, trig_px, trig_lbl, t_idx)
                continue

            # Still open at bar close: mark to close & settle exact funding over (last_mark_ms, b_close_ms].
            d_px = float(side * pos_obj["qty"] * (b_close - pos_obj["last_mark_price"]))
            d_fund = _funding_for(
                sym, side, pos_obj["last_mark_ms"], b_close_ms, ep, pos_obj["notional_usdt"]
            )
            pos_obj["cum_funding_usdt"] += d_fund
            pos_obj["last_mark_price"] = b_close
            pos_obj["last_mark_ms"] = b_close_ms
            delta = d_px + d_fund
            bar_pnl += delta
            bar_r += delta / pos_obj["unit_risk_usdt"]
            sleeve_pnl_mat[t_idx, slv_to_col[pos_obj["sleeve"]]] += delta
            cur_notional = float(pos_obj["qty"] * b_close)
            gross_end += cur_notional
            maint_end += cur_notional * pos_obj["maint_margin_rate"]
            survivors.append(pos_obj)

        # Force-close remaining positions at end of unified grid.
        if t_idx == n_grid - 1 and survivors:
            for pos_obj in survivors:
                ex_cost = float(pos_obj["notional_usdt"] * cost_rate)
                pos_obj["exit_cost_usdt"] = ex_cost
                bar_pnl -= ex_cost
                bar_r -= ex_cost / pos_obj["unit_risk_usdt"]
                sleeve_pnl_mat[t_idx, slv_to_col[pos_obj["sleeve"]]] -= ex_cost
                _finalize_trade(
                    pos_obj,
                    pos_obj["last_mark_ms"],
                    pos_obj["last_mark_price"],
                    "end_of_data",
                    t_idx,
                )
            survivors = []
            gross_end = 0.0
            maint_end = 0.0

        active = survivors
        mtm_close_ms[t_idx] = bar_close_guess
        mtm_bar_pnl[t_idx] = bar_pnl
        mtm_bar_r[t_idx] = bar_r
        mtm_gross_notional[t_idx] = gross_end
        mtm_concurrent[t_idx] = len(active)
        mtm_init_margin[t_idx] = gross_end / max(float(max_margin_leverage), 1e-9)
        mtm_maint_margin[t_idx] = maint_end

    equity_curve = eq_base + np.cumsum(mtm_bar_pnl)
    hourly_mtm = pd.DataFrame(
        {
            "open_ms": grid_open_ms,
            "close_ms": mtm_close_ms,
            "bar_pnl_usdt": mtm_bar_pnl,
            "bar_pct": mtm_bar_pnl / eq_base,
            "bar_R": mtm_bar_r,
            "equity_usdt": equity_curve,
            "gross_notional_usdt": mtm_gross_notional,
            "concurrent_legs": mtm_concurrent,
            "init_margin_usdt": mtm_init_margin,
            "maint_margin_usdt": mtm_maint_margin,
        }
    )
    sleeve_mtm = pd.DataFrame(sleeve_pnl_mat, columns=sleeves)
    trades_df = pd.DataFrame(closed_trades)
    skipped_df = pd.DataFrame(skipped_records)

    metrics = compute_mtm_diagnostics(hourly_mtm, sleeve_mtm, account_equity_usdt=eq_base)
    metrics["trades"] = len(trades_df)
    metrics["cost_bp_per_side"] = float(cost_bp_per_side)
    metrics["adverse_funding_mult"] = float(adverse_funding_mult)
    metrics["tie_break_mode"] = tie_break_mode
    metrics["intrabar_order"] = intrabar_order
    metrics["sizing_mode"] = sizing_mode

    eq_safe = np.maximum(equity_curve, 1e-9)
    maint_buffer = equity_curve - mtm_maint_margin
    skip_reasons = (
        skipped_df["reason"].value_counts().to_dict() if not skipped_df.empty else {}
    )
    feasibility = {
        "feasible_500_mode": bool(feasible_500_mode),
        "account_equity_usdt": eq_base,
        "base_notional_usdt": base_notional,
        "n_orders_submitted": int(n_submitted),
        "n_orders_filled": int(n_filled),
        "n_orders_skipped": len(skipped_df),
        "n_orders_clipped": int(n_clipped),
        "skip_reasons": {str(k): int(v) for k, v in skip_reasons.items()},
        "peak_concurrent_legs": int(mtm_concurrent.max()) if len(mtm_concurrent) else 0,
        "peak_gross_notional_usdt": float(mtm_gross_notional.max()) if len(mtm_gross_notional) else 0.0,
        "peak_gross_leverage": float(mtm_gross_notional.max() / eq_base) if len(mtm_gross_notional) else 0.0,
        "peak_mtm_gross_leverage": float(np.max(mtm_gross_notional / eq_safe)) if len(mtm_gross_notional) else 0.0,
        "peak_init_margin_usdt": float(mtm_init_margin.max()) if len(mtm_init_margin) else 0.0,
        "peak_margin_usage_pct": float(np.max(mtm_init_margin / eq_safe)) if len(mtm_init_margin) else 0.0,
        "min_equity_usdt": float(equity_curve.min()) if len(equity_curve) else eq_base,
        "min_maint_margin_buffer_usdt": float(maint_buffer.min()) if len(maint_buffer) else eq_base,
        "liquidation_breached": bool((maint_buffer <= 0.0).any()) if len(maint_buffer) else False,
    }
    return L3SimulationResult(
        trades=trades_df,
        hourly_mtm=hourly_mtm,
        sleeve_mtm=sleeve_mtm,
        skipped_orders=skipped_df,
        metrics=metrics,
        feasibility=feasibility,
    )


def run_collision_invariance_2x2(
    bars_by_symbol: dict[str, pd.DataFrame],
    intents_df: pd.DataFrame,
    *,
    tie_break_pair: tuple[TieBreakMode, TieBreakMode] = ("priority_desc", "priority_asc"),
    **sim_kwargs: Any,
) -> dict[str, Any]:
    """2x2 collision-invariance test: tie-break order x intrabar stop/target ordering."""
    cells: dict[str, dict[str, Any]] = {}
    nets: list[float] = []
    rdds: list[float] = []
    for tb in tie_break_pair:
        for io in ("adverse_first", "favorable_first"):
            res = simulate_l3_portfolio(
                bars_by_symbol,
                intents_df,
                tie_break_mode=tb,
                intrabar_order=io,  # type: ignore[arg-type]
                **sim_kwargs,
            )
            key = f"{tb}|{io}"
            m = res.metrics
            cells[key] = {
                "trades": m["trades"],
                "net_pct": m["net_pct"],
                "net_R": m["net_R"],
                "R_over_DD": m["R_over_DD"],
                "max_dd_pct": m["max_dd_pct"],
                "sharpe_daily_ann": m["sharpe_daily_ann"],
            }
            nets.append(float(m["net_pct"]))
            if m["R_over_DD"] is not None:
                rdds.append(float(m["R_over_DD"]))

    min_net, max_net = min(nets), max(nets)
    denom = max(abs(max_net), abs(min_net), 1e-9)
    return {
        "cells": cells,
        "delta_net_pct": float(max_net - min_net),
        "delta_r_over_dd": float(max(rdds) - min(rdds)) if rdds else 0.0,
        "relative_spread_pct": float((max_net - min_net) / denom),
        "all_cells_positive": bool(all(x > 0.0 for x in nets)),
        "sign_invariant": bool(all(x > 0.0 for x in nets) or all(x < 0.0 for x in nets)),
    }


def run_cost_and_funding_stress_suite(
    bars_by_symbol: dict[str, pd.DataFrame],
    intents_df: pd.DataFrame,
    *,
    cost_bps: Sequence[float] = DEFAULT_COST_STRESS_BPS,
    funding_mults: Sequence[float] = (1.0, 2.0),
    **sim_kwargs: Any,
) -> dict[str, dict[str, Any]]:
    """Evaluate portfolio across cost stress (10/15/20 bp/s) x funding stress (1x/2x)."""
    grid: dict[str, dict[str, Any]] = {}
    for cbp in cost_bps:
        for fm in funding_mults:
            res = simulate_l3_portfolio(
                bars_by_symbol,
                intents_df,
                cost_bp_per_side=float(cbp),
                adverse_funding_mult=float(fm),
                **sim_kwargs,
            )
            key = f"cost_{cbp:g}bp_fund_{fm:g}x"
            grid[key] = {
                "trades": res.metrics["trades"],
                "net_pct": res.metrics["net_pct"],
                "net_R": res.metrics["net_R"],
                "R_over_DD": res.metrics["R_over_DD"],
                "max_dd_pct": res.metrics["max_dd_pct"],
                "sharpe_daily_ann": res.metrics["sharpe_daily_ann"],
                "liquidation_breached": res.feasibility["liquidation_breached"],
            }
    return grid


__all__ = [
    "_check_intrabar_triggers",
    "_prepare_ohlc_bars",
    "_sort_tie_break",
    "_to_ledger",
    "run_collision_invariance_2x2",
    "run_cost_and_funding_stress_suite",
    "signals_to_intents",
    "simulate_l3_portfolio",
]
