"""L2 single-asset & 2-leg pair RV simulators and falsification probes."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import numpy as np
import pandas as pd

from .constants import (
    DAY_MS,
    DEFAULT_COST_BP_PER_SIDE,
    HOUR_MS,
    MAX_HOLD_MS,
    SimulationResult,
)
from .funding import FundingLedger
from .metrics import _build_equity_curve, _empty_metrics, compute_trade_metrics


def _prepare_bars(bars_df: pd.DataFrame) -> pd.DataFrame:
    required = {"open_ms", "open", "close"}
    missing = required - set(bars_df.columns)
    if missing:
        raise ValueError(f"bars_df missing required columns: {sorted(missing)}")
    b = bars_df.copy()
    b["open_ms"] = pd.to_numeric(b["open_ms"], errors="raise").astype("int64")
    b["open"] = pd.to_numeric(b["open"], errors="raise").astype("float64")
    b["close"] = pd.to_numeric(b["close"], errors="raise").astype("float64")
    if "close_ms" in b.columns:
        b["close_ms"] = pd.to_numeric(b["close_ms"], errors="raise").astype("int64")
    elif "available_ms" in b.columns:
        b["close_ms"] = pd.to_numeric(b["available_ms"], errors="raise").astype("int64")
    else:
        step = int(b["open_ms"].diff().median()) if len(b) > 1 else HOUR_MS
        b["close_ms"] = b["open_ms"] + step
    return (
        b.sort_values("open_ms", kind="mergesort")
        .drop_duplicates(subset=["open_ms"], keep="last")
        .reset_index(drop=True)
    )


def _compute_causal_daily_vol(
    close: np.ndarray,
    open_ms: np.ndarray,
    *,
    lookback_bars: int,
    vol_floor_pct: float,
) -> np.ndarray:
    """Trailing daily volatility indexed so entry bar i uses ONLY bars <= i-1 (causal)."""
    n = len(close)
    out = np.full(n, float(vol_floor_pct), dtype="float64")
    if n < 3:
        return out
    dt_med = float(np.median(np.diff(open_ms)))
    bars_per_day = max(1.0, DAY_MS / max(dt_med, 1.0))
    log_ret = pd.Series(np.log(np.maximum(close, 1e-12))).diff()
    # Shift by 1 so bar i's unit risk only depends on closes <= i-1 (strictly prior to bar i open).
    roll_std = log_ret.rolling(max(2, lookback_bars), min_periods=max(2, min(12, lookback_bars))).std()
    daily_vol = (roll_std.shift(1) * np.sqrt(bars_per_day)).to_numpy(dtype="float64")
    finite = np.isfinite(daily_vol)
    out[finite] = np.maximum(daily_vol[finite], float(vol_floor_pct))
    return out


def _prepare_signals(
    signals_df: pd.DataFrame,
    open_ms: np.ndarray,
    *,
    decision_col: str,
    signal_col: str,
    delay_bars: int,
    invert_signals: bool,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    if decision_col not in signals_df.columns or signal_col not in signals_df.columns:
        raise ValueError(f"signals_df requires '{decision_col}' and '{signal_col}'")
    if signals_df.empty:
        return (
            np.empty(0, dtype="int64"),
            np.empty(0, dtype="int64"),
            np.empty(0, dtype="int64"),
        )
    s = signals_df[[decision_col, signal_col]].copy()
    s[decision_col] = pd.to_numeric(s[decision_col], errors="raise").astype("int64")
    raw_sig = pd.to_numeric(s[signal_col], errors="coerce").fillna(0.0).to_numpy(dtype="float64")
    sig = np.sign(raw_sig).astype("int64")
    if invert_signals:
        sig = -sig
    s["sig"] = sig
    s = (
        s.sort_values(decision_col, kind="mergesort")
        .drop_duplicates(subset=[decision_col], keep="last")
        .reset_index(drop=True)
    )
    dec = s[decision_col].to_numpy(dtype="int64")
    sig = s["sig"].to_numpy(dtype="int64")
    # k+1 fill: first bar open with open_ms >= decision_ms (+ optional falsification delay_bars).
    fill_idx = np.searchsorted(open_ms, dec, side="left") + int(delay_bars)
    valid = (fill_idx >= 0) & (fill_idx < len(open_ms))
    dec = dec[valid]
    sig = sig[valid]
    fill_idx = fill_idx[valid]
    # Enforce hard invariant: fill open_ms >= decision_ms.
    if len(fill_idx) > 0:
        assert np.all(open_ms[fill_idx] >= dec), "Fill open_ms violated causality (< decision_ms)"
    return dec, sig, fill_idx


def _find_cap_exit(
    open_ms: np.ndarray,
    close_ms: np.ndarray,
    entry_idx: int,
    *,
    max_hold_ms: int,
    hold_bars: int | None,
) -> tuple[int, int, str]:
    """Return (exit_bar_idx, exit_ms, exit_kind) where exit_kind is 'open' or 'close'."""
    n = len(open_ms)
    cap_ms = int(open_ms[entry_idx]) + int(max_hold_ms)
    # Find last bar open strictly <= cap_ms (hard cap: exit_ms - entry_ms <= max_hold_ms).
    idx_after = int(np.searchsorted(open_ms, cap_ms, side="right")) - 1
    cap_idx = max(entry_idx, min(idx_after, n - 1))
    use_close = False
    if hold_bars is not None:
        hb_idx = entry_idx + int(hold_bars)
        if hb_idx <= cap_idx:
            cap_idx = min(hb_idx, n - 1)
    if cap_idx == n - 1 and int(open_ms[cap_idx]) < cap_ms and int(close_ms[cap_idx]) <= cap_ms:
        use_close = True
    if use_close:
        return cap_idx, int(close_ms[cap_idx]), "close"
    return cap_idx, int(open_ms[cap_idx]), "open"


def simulate_l2_trades(
    bars_df: pd.DataFrame,
    signals_df: pd.DataFrame,
    *,
    funding_ledger: FundingLedger | pd.DataFrame | None = None,
    cost_bp_per_side: float = DEFAULT_COST_BP_PER_SIDE,
    max_hold_ms: int = MAX_HOLD_MS,
    vol_col: str | None = None,
    vol_lookback_bars: int = 168,
    vol_floor_pct: float = 0.002,
    adverse_funding_mult: float = 1.0,
    delay_bars: int = 0,
    invert_signals: bool = False,
    decision_col: str = "decision_ms",
    signal_col: str = "signal",
    exit_on_flat: bool = True,
    exit_on_flip: bool = True,
    hold_bars: int | None = None,
) -> SimulationResult:
    """Single-asset fixed-unit-risk L2 trade simulator (zero compounding, k+1 open fill)."""
    if max_hold_ms > MAX_HOLD_MS:
        raise ValueError(f"max_hold_ms={max_hold_ms} exceeds hard 21d cap ({MAX_HOLD_MS})")
    if delay_bars < 0:
        raise ValueError("delay_bars must be >= 0")

    bars = _prepare_bars(bars_df)
    if bars.empty or signals_df.empty:
        empty = pd.DataFrame()
        return SimulationResult(
            trades=empty,
            metrics=_empty_metrics(leg_weight_total=1.0),
            equity_curve=_build_equity_curve(empty),
        )

    open_ms = bars["open_ms"].to_numpy(dtype="int64")
    close_ms = bars["close_ms"].to_numpy(dtype="int64")
    opens = bars["open"].to_numpy(dtype="float64")
    closes = bars["close"].to_numpy(dtype="float64")
    total_span_ms = int(close_ms[-1] - open_ms[0])

    if vol_col is not None:
        if vol_col not in bars.columns:
            raise ValueError(f"vol_col='{vol_col}' not found in bars_df")
        raw_vol = pd.to_numeric(bars[vol_col], errors="coerce").to_numpy(dtype="float64")
        unit_risk = np.where(
            np.isfinite(raw_vol) & (raw_vol > 0.0),
            np.maximum(raw_vol, float(vol_floor_pct)),
            float(vol_floor_pct),
        )
    else:
        unit_risk = _compute_causal_daily_vol(
            closes, open_ms, lookback_bars=vol_lookback_bars, vol_floor_pct=vol_floor_pct
        )

    ledger: FundingLedger | None
    if funding_ledger is None:
        ledger = None
    elif isinstance(funding_ledger, FundingLedger):
        ledger = funding_ledger
    else:
        ledger = FundingLedger(funding_ledger)

    dec_arr, sig_arr, fill_arr = _prepare_signals(
        signals_df,
        open_ms,
        decision_col=decision_col,
        signal_col=signal_col,
        delay_bars=delay_bars,
        invert_signals=invert_signals,
    )

    cost_rt = 2.0 * (float(cost_bp_per_side) / 10_000.0)
    records: list[dict[str, Any]] = []

    pos_side = 0
    entry_idx = -1
    entry_dec_ms = -1
    cap_idx = -1
    cap_exit_ms = -1
    cap_kind = "open"

    def _record_trade(exit_bar_idx: int, exit_ms: int, exit_price: float, reason: str) -> None:
        entry_ms = int(open_ms[entry_idx])
        entry_price = float(opens[entry_idx])
        assert entry_ms >= entry_dec_ms, "Causal fill violated: entry_ms < decision_ms"
        assert exit_ms - entry_ms <= max_hold_ms, (
            f"Max hold violated: {(exit_ms - entry_ms) / HOUR_MS:.2f}h > {max_hold_ms / HOUR_MS:.2f}h"
        )
        price_pct = float(pos_side) * (exit_price - entry_price) / entry_price
        if ledger is not None:
            fund_pct, n_fund, fund_rate_sum = ledger.cashflow(
                side=pos_side,
                entry_ms=entry_ms,
                exit_ms=exit_ms,
                entry_price=entry_price,
                adverse_funding_mult=adverse_funding_mult,
            )
        else:
            fund_pct, n_fund, fund_rate_sum = 0.0, 0, 0.0
        gross_pct = price_pct + fund_pct
        net_pct = gross_pct - cost_rt
        risk = float(unit_risk[entry_idx])
        records.append(
            {
                "decision_ms": int(entry_dec_ms),
                "entry_ms": entry_ms,
                "exit_ms": int(exit_ms),
                "entry_idx": int(entry_idx),
                "exit_idx": int(exit_bar_idx),
                "side": int(pos_side),
                "entry_price": entry_price,
                "exit_price": float(exit_price),
                "hold_h": float((exit_ms - entry_ms) / HOUR_MS),
                "unit_risk_pct": risk,
                "gross_price_pct": price_pct,
                "funding_pct": fund_pct,
                "n_funding_settlements": int(n_fund),
                "signed_funding_rate_sum": fund_rate_sum,
                "gross_pct": gross_pct,
                "cost_pct": cost_rt,
                "net_pct": net_pct,
                "gross_R": gross_pct / risk,
                "net_R": net_pct / risk,
                "exit_reason": reason,
            }
        )

    for k in range(len(fill_arr)):
        sig = int(sig_arr[k])
        f_idx = int(fill_arr[k])
        dec = int(dec_arr[k])

        # First close active trade if its hold cap expired on or before this bar open.
        if pos_side != 0 and f_idx >= cap_idx:
            exit_px = float(closes[cap_idx]) if cap_kind == "close" else float(opens[cap_idx])
            _record_trade(cap_idx, cap_exit_ms, exit_px, "max_hold")
            pos_side = 0

        if pos_side == 0:
            if sig != 0:
                pos_side = sig
                entry_idx = f_idx
                entry_dec_ms = dec
                cap_idx, cap_exit_ms, cap_kind = _find_cap_exit(
                    open_ms, close_ms, entry_idx, max_hold_ms=max_hold_ms, hold_bars=hold_bars
                )
        else:
            if sig == 0 and exit_on_flat and f_idx > entry_idx:
                _record_trade(f_idx, int(open_ms[f_idx]), float(opens[f_idx]), "signal_flat")
                pos_side = 0
            elif sig == -pos_side and exit_on_flip and f_idx > entry_idx:
                _record_trade(f_idx, int(open_ms[f_idx]), float(opens[f_idx]), "signal_flip")
                pos_side = sig
                entry_idx = f_idx
                entry_dec_ms = dec
                cap_idx, cap_exit_ms, cap_kind = _find_cap_exit(
                    open_ms, close_ms, entry_idx, max_hold_ms=max_hold_ms, hold_bars=hold_bars
                )

    if pos_side != 0:
        exit_px = float(closes[cap_idx]) if cap_kind == "close" else float(opens[cap_idx])
        reason = "max_hold" if cap_idx < len(open_ms) - 1 else "end_of_data"
        _record_trade(cap_idx, cap_exit_ms, exit_px, reason)

    trades_df = pd.DataFrame(records)
    metrics = compute_trade_metrics(trades_df, total_span_ms=total_span_ms, leg_weight_total=1.0)
    return SimulationResult(
        trades=trades_df,
        metrics=metrics,
        equity_curve=_build_equity_curve(trades_df),
    )


def simulate_pair_rv_trades(
    bars_a_df: pd.DataFrame,
    bars_b_df: pd.DataFrame,
    signals_df: pd.DataFrame,
    *,
    funding_ledger_a: FundingLedger | pd.DataFrame | None = None,
    funding_ledger_b: FundingLedger | pd.DataFrame | None = None,
    leg_weight: float = 0.5,
    cost_bp_per_side: float = DEFAULT_COST_BP_PER_SIDE,
    max_hold_ms: int = MAX_HOLD_MS,
    vol_lookback_bars: int = 168,
    vol_floor_pct: float = 0.002,
    adverse_funding_mult: float = 1.0,
    delay_bars: int = 0,
    invert_signals: bool = False,
    decision_col: str = "decision_ms",
    signal_col: str = "signal",
    exit_on_flat: bool = True,
    exit_on_flip: bool = True,
    hold_bars: int | None = None,
) -> SimulationResult:
    """2-leg market-neutral RV simulator (signal=+1: long A, short B).

    Default `leg_weight=0.5` puts 0.5 notional on each leg (gross = 1.0x), paying 10 bp/side
    on BOTH legs and settling BOTH legs' exact mark_klines funding.
    """
    if max_hold_ms > MAX_HOLD_MS:
        raise ValueError(f"max_hold_ms={max_hold_ms} exceeds hard 21d cap ({MAX_HOLD_MS})")
    if leg_weight <= 0.0:
        raise ValueError("leg_weight must be > 0")
    if delay_bars < 0:
        raise ValueError("delay_bars must be >= 0")

    ba = _prepare_bars(bars_a_df)
    bb = _prepare_bars(bars_b_df)
    paired = ba[["open_ms", "close_ms", "open", "close"]].merge(
        bb[["open_ms", "open", "close"]], on="open_ms", suffixes=("_a", "_b")
    )
    leg_weight_total = 2.0 * float(leg_weight)
    if paired.empty or signals_df.empty:
        empty = pd.DataFrame()
        return SimulationResult(
            trades=empty,
            metrics=_empty_metrics(leg_weight_total=leg_weight_total),
            equity_curve=_build_equity_curve(empty),
        )

    paired = paired.sort_values("open_ms", kind="mergesort").reset_index(drop=True)
    open_ms = paired["open_ms"].to_numpy(dtype="int64")
    close_ms = paired["close_ms"].to_numpy(dtype="int64")
    open_a = paired["open_a"].to_numpy(dtype="float64")
    close_a = paired["close_a"].to_numpy(dtype="float64")
    open_b = paired["open_b"].to_numpy(dtype="float64")
    close_b = paired["close_b"].to_numpy(dtype="float64")
    total_span_ms = int(close_ms[-1] - open_ms[0])

    # Causal spread daily vol based on leg_weight * (log_ret_a - log_ret_b).
    ratio = np.maximum(close_a, 1e-12) / np.maximum(close_b, 1e-12)
    unit_risk = _compute_causal_daily_vol(
        ratio, open_ms, lookback_bars=vol_lookback_bars, vol_floor_pct=vol_floor_pct / float(leg_weight)
    ) * float(leg_weight)
    unit_risk = np.maximum(unit_risk, float(vol_floor_pct))

    def _to_ledger(obj: FundingLedger | pd.DataFrame | None) -> FundingLedger | None:
        if obj is None:
            return None
        return obj if isinstance(obj, FundingLedger) else FundingLedger(obj)

    la = _to_ledger(funding_ledger_a)
    lb = _to_ledger(funding_ledger_b)

    dec_arr, sig_arr, fill_arr = _prepare_signals(
        signals_df,
        open_ms,
        decision_col=decision_col,
        signal_col=signal_col,
        delay_bars=delay_bars,
        invert_signals=invert_signals,
    )

    cost_per_leg = float(leg_weight) * 2.0 * (float(cost_bp_per_side) / 10_000.0)
    cost_total = 2.0 * cost_per_leg
    records: list[dict[str, Any]] = []

    pos_side = 0
    entry_idx = -1
    entry_dec_ms = -1
    cap_idx = -1
    cap_exit_ms = -1
    cap_kind = "open"

    def _record_pair(
        exit_bar_idx: int, exit_ms: int, exit_px_a: float, exit_px_b: float, reason: str
    ) -> None:
        entry_ms = int(open_ms[entry_idx])
        ea, eb = float(open_a[entry_idx]), float(open_b[entry_idx])
        assert entry_ms >= entry_dec_ms, "Causal pair fill violated: entry_ms < decision_ms"
        assert exit_ms - entry_ms <= max_hold_ms, (
            f"Pair max hold violated: {(exit_ms - entry_ms) / HOUR_MS:.2f}h"
        )
        # side=+1 => +leg_weight A, -leg_weight B.
        pa = float(leg_weight) * float(pos_side) * (exit_px_a - ea) / ea
        pb = float(leg_weight) * float(-pos_side) * (exit_px_b - eb) / eb
        if la is not None:
            fa_raw, na, _ = la.cashflow(
                side=pos_side,
                entry_ms=entry_ms,
                exit_ms=exit_ms,
                entry_price=ea,
                adverse_funding_mult=adverse_funding_mult,
            )
        else:
            fa_raw, na = 0.0, 0
        if lb is not None:
            fb_raw, nb, _ = lb.cashflow(
                side=-pos_side,
                entry_ms=entry_ms,
                exit_ms=exit_ms,
                entry_price=eb,
                adverse_funding_mult=adverse_funding_mult,
            )
        else:
            fb_raw, nb = 0.0, 0
        fa = float(leg_weight) * fa_raw
        fb = float(leg_weight) * fb_raw
        price_pct = pa + pb
        fund_pct = fa + fb
        gross_pct = price_pct + fund_pct
        net_pct = gross_pct - cost_total
        risk = float(unit_risk[entry_idx])
        records.append(
            {
                "decision_ms": int(entry_dec_ms),
                "entry_ms": entry_ms,
                "exit_ms": int(exit_ms),
                "entry_idx": int(entry_idx),
                "exit_idx": int(exit_bar_idx),
                "side": int(pos_side),
                "entry_price_a": ea,
                "exit_price_a": float(exit_px_a),
                "entry_price_b": eb,
                "exit_price_b": float(exit_px_b),
                "leg_weight": float(leg_weight),
                "hold_h": float((exit_ms - entry_ms) / HOUR_MS),
                "unit_risk_pct": risk,
                "leg_a_price_pct": pa,
                "leg_b_price_pct": pb,
                "leg_a_funding_pct": fa,
                "leg_b_funding_pct": fb,
                "leg_a_cost_pct": cost_per_leg,
                "leg_b_cost_pct": cost_per_leg,
                "n_funding_settlements_a": int(na),
                "n_funding_settlements_b": int(nb),
                "gross_price_pct": price_pct,
                "funding_pct": fund_pct,
                "gross_pct": gross_pct,
                "cost_pct": cost_total,
                "net_pct": net_pct,
                "gross_R": gross_pct / risk,
                "net_R": net_pct / risk,
                "exit_reason": reason,
            }
        )

    for k in range(len(fill_arr)):
        sig = int(sig_arr[k])
        f_idx = int(fill_arr[k])
        dec = int(dec_arr[k])

        if pos_side != 0 and f_idx >= cap_idx:
            ea_x = float(close_a[cap_idx]) if cap_kind == "close" else float(open_a[cap_idx])
            eb_x = float(close_b[cap_idx]) if cap_kind == "close" else float(open_b[cap_idx])
            _record_pair(cap_idx, cap_exit_ms, ea_x, eb_x, "max_hold")
            pos_side = 0

        if pos_side == 0:
            if sig != 0:
                pos_side = sig
                entry_idx = f_idx
                entry_dec_ms = dec
                cap_idx, cap_exit_ms, cap_kind = _find_cap_exit(
                    open_ms, close_ms, entry_idx, max_hold_ms=max_hold_ms, hold_bars=hold_bars
                )
        else:
            if sig == 0 and exit_on_flat and f_idx > entry_idx:
                _record_pair(
                    f_idx, int(open_ms[f_idx]), float(open_a[f_idx]), float(open_b[f_idx]), "signal_flat"
                )
                pos_side = 0
            elif sig == -pos_side and exit_on_flip and f_idx > entry_idx:
                _record_pair(
                    f_idx, int(open_ms[f_idx]), float(open_a[f_idx]), float(open_b[f_idx]), "signal_flip"
                )
                pos_side = sig
                entry_idx = f_idx
                entry_dec_ms = dec
                cap_idx, cap_exit_ms, cap_kind = _find_cap_exit(
                    open_ms, close_ms, entry_idx, max_hold_ms=max_hold_ms, hold_bars=hold_bars
                )

    if pos_side != 0:
        ea_x = float(close_a[cap_idx]) if cap_kind == "close" else float(open_a[cap_idx])
        eb_x = float(close_b[cap_idx]) if cap_kind == "close" else float(open_b[cap_idx])
        reason = "max_hold" if cap_idx < len(open_ms) - 1 else "end_of_data"
        _record_pair(cap_idx, cap_exit_ms, ea_x, eb_x, reason)

    trades_df = pd.DataFrame(records)
    metrics = compute_trade_metrics(
        trades_df, total_span_ms=total_span_ms, leg_weight_total=leg_weight_total
    )
    return SimulationResult(
        trades=trades_df,
        metrics=metrics,
        equity_curve=_build_equity_curve(trades_df),
    )


def run_delay_sweep(
    bars_df: pd.DataFrame,
    signals_df: pd.DataFrame,
    *,
    delays: Sequence[int] = (0, 1, 3, 12),
    **sim_kwargs: Any,
) -> dict[int, dict[str, Any]]:
    """Run signal-delay falsification sweep (default +0/+1/+3/+12 bars)."""
    return {
        int(d): simulate_l2_trades(bars_df, signals_df, delay_bars=int(d), **sim_kwargs).metrics
        for d in delays
    }


def run_inversion_probe(
    bars_df: pd.DataFrame,
    signals_df: pd.DataFrame,
    **sim_kwargs: Any,
) -> dict[str, Any]:
    """Run inverted-signal falsification probe."""
    return simulate_l2_trades(bars_df, signals_df, invert_signals=True, **sim_kwargs).metrics


def run_permutation_pvalue(
    bars_df: pd.DataFrame,
    signals_df: pd.DataFrame,
    *,
    n_perm: int = 200,
    block_size: int = 24,
    mode: str = "circular",
    seed: int = 42,
    decision_col: str = "decision_ms",
    signal_col: str = "signal",
    cost_bp_per_side: float = DEFAULT_COST_BP_PER_SIDE,
    funding_ledger: FundingLedger | pd.DataFrame | None = None,
    max_hold_ms: int = MAX_HOLD_MS,
    metric_key: str = "net_pct",
    **sim_kwargs: Any,
) -> dict[str, Any]:
    """Full L2 simulator circular-shift / block permutation p-value on `signals_df`."""
    base = simulate_l2_trades(
        bars_df,
        signals_df,
        funding_ledger=funding_ledger,
        cost_bp_per_side=cost_bp_per_side,
        max_hold_ms=max_hold_ms,
        decision_col=decision_col,
        signal_col=signal_col,
        **sim_kwargs,
    )
    obs = float(base.metrics[metric_key]) if base.metrics.get(metric_key) is not None else 0.0
    n = len(signals_df)
    if n < 2:
        return {
            "observed": obs,
            "metric_key": metric_key,
            "p_value": 1.0,
            "z_score": 0.0,
            "null_mean": 0.0,
            "null_std": 0.0,
            "null_p50": 0.0,
            "null_p95": 0.0,
            "null_p99": 0.0,
            "n_perm": 0,
            "mode": mode,
            "block_size": int(block_size),
        }

    s_base = signals_df[[decision_col, signal_col]].sort_values(decision_col).reset_index(drop=True)
    sig_vals = s_base[signal_col].to_numpy()
    dec_vals = s_base[decision_col].to_numpy()
    blk = max(1, min(int(block_size), n // 2))
    rng = np.random.default_rng(seed)
    null = np.empty(n_perm, dtype="float64")

    if mode == "circular":
        lo_shift = blk
        hi_shift = max(lo_shift + 1, n - blk)
        for i in range(n_perm):
            shift = int(rng.integers(lo_shift, hi_shift))
            perm_df = pd.DataFrame({decision_col: dec_vals, signal_col: np.roll(sig_vals, shift)})
            res = simulate_l2_trades(
                bars_df,
                perm_df,
                funding_ledger=funding_ledger,
                cost_bp_per_side=cost_bp_per_side,
                max_hold_ms=max_hold_ms,
                decision_col=decision_col,
                signal_col=signal_col,
                **sim_kwargs,
            )
            val = res.metrics.get(metric_key)
            null[i] = float(val) if val is not None else 0.0
    elif mode == "block":
        blocks = [sig_vals[j : j + blk] for j in range(0, n, blk)]
        m = len(blocks)
        for i in range(n_perm):
            order = rng.permutation(m)
            perm_sig = np.concatenate([blocks[j] for j in order])
            perm_df = pd.DataFrame({decision_col: dec_vals, signal_col: perm_sig})
            res = simulate_l2_trades(
                bars_df,
                perm_df,
                funding_ledger=funding_ledger,
                cost_bp_per_side=cost_bp_per_side,
                max_hold_ms=max_hold_ms,
                decision_col=decision_col,
                signal_col=signal_col,
                **sim_kwargs,
            )
            val = res.metrics.get(metric_key)
            null[i] = float(val) if val is not None else 0.0
    else:
        raise ValueError(f"Unknown permutation mode '{mode}'; expected 'circular' or 'block'")

    null_mean = float(np.mean(null))
    null_std = float(np.std(null, ddof=1)) if n_perm > 1 else 0.0
    p_val = float((1 + int(np.sum(null >= obs))) / (1 + n_perm))
    z_score = float((obs - null_mean) / null_std) if null_std > 0.0 else 0.0
    return {
        "observed": obs,
        "metric_key": metric_key,
        "p_value": p_val,
        "z_score": z_score,
        "null_mean": null_mean,
        "null_std": null_std,
        "null_p50": float(np.quantile(null, 0.50)),
        "null_p95": float(np.quantile(null, 0.95)),
        "null_p99": float(np.quantile(null, 0.99)),
        "n_perm": int(n_perm),
        "mode": mode,
        "block_size": int(blk),
    }


__all__ = [
    "_compute_causal_daily_vol",
    "_find_cap_exit",
    "_prepare_bars",
    "_prepare_signals",
    "run_delay_sweep",
    "run_inversion_probe",
    "run_permutation_pvalue",
    "simulate_l2_trades",
    "simulate_pair_rv_trades",
]
