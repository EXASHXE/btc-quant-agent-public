"""Pure-Decimal ABI-V4 bar/S2 payload builders for isolated portfolio parity runs."""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from quant_core.plugins.sp2_portfolio_core import format_feature_decimal_lossless

from ...data import MAJORS_3
from ...data.exogenous import HOUR_MS, admit_exogenous_manifest


def _float_to_dec_str(val: float | None) -> str | None:
    if val is None:
        return None
    return format_feature_decimal_lossless(float(val))


def _finite_float_to_dec_str(val: float, cache: dict[float, str | None]) -> str | None:
    """Fast lossless ABI-V4 decimal formatter matching format_feature_decimal_lossless bit-for-bit."""
    hit = cache.get(val)
    if hit is not None:
        return hit
    if val == 0.0:
        cache[val] = "0"
        return "0"
    if not math.isfinite(val):
        return None
    r = repr(val)
    e_pos = r.find("e")
    if e_pos == -1:
        e_pos = r.find("E")
    if e_pos == -1:
        out: str | None = r.removesuffix(".0")
    else:
        exp_i = int(r[e_pos + 1 :])
        mant = r[:e_pos]
        if mant[0] == "-":
            sign = "-"
            mant = mant[1:]
        else:
            sign = ""
        dot_pos = mant.find(".")
        if dot_pos == -1:
            int_len = len(mant)
            digits = mant
            frac_len = 0
        else:
            int_len = dot_pos
            digits = mant[:dot_pos] + mant[dot_pos + 1 :]
            frac_len = len(digits) - int_len
        if exp_i < 0 and (frac_len - exp_i) <= 24 and int_len == 1:
            out = f"{sign}0.{'0' * (-exp_i - 1)}{digits}"
        elif 0 < exp_i <= 35 - int_len and exp_i >= frac_len:
            out = f"{sign}{digits}{'0' * (exp_i - frac_len)}"
        else:
            out = format_feature_decimal_lossless(val)
    if len(cache) < 65536:
        cache[val] = out
    return out


def _s2_value_to_strict_str(val: float) -> str:
    """Render S2 float as fixed-point decimal string within ABI-V4 24-fraction-digit grammar."""
    d = Decimal(repr(float(val)))
    exp = d.as_tuple().exponent
    if isinstance(exp, int) and exp < -12:
        d = d.quantize(Decimal("0.000000000001"))
    if d == 0:
        return "0"
    rendered = format(d, "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


def load_s2_tables_for_export(
    *,
    exogenous_root: str | Path | None = None,
    exogenous_data: Mapping[str, pd.DataFrame] | None = None,
) -> dict[str, pd.DataFrame]:
    """Load verified S2 tables (qqq, stablecoin_supply, btc_etf_net_flow_musd) for offline parity."""
    req = ("qqq", "stablecoin_supply", "btc_etf_net_flow_musd")
    if exogenous_data is not None:
        return {
            k: exogenous_data[k].sort_values("available_ms", kind="mergesort").reset_index(drop=True)
            for k in req
            if k in exogenous_data
        }
    root, doc, _ = admit_exogenous_manifest(exogenous_root)
    series_map = doc.get("series", {})
    out: dict[str, pd.DataFrame] = {}
    for k in req:
        meta = series_map.get(k)
        if meta and meta.get("status") == "OK":
            out[k] = (
                pd.read_parquet(root / meta["filename"])
                .sort_values("available_ms", kind="mergesort")
                .reset_index(drop=True)
            )
    return out


def _build_s2_index(
    s2_tables: Mapping[str, pd.DataFrame],
) -> list[tuple[str, bool, list[int], list[dict[str, Any] | None]]]:
    """Pre-extract sorted timestamps and pre-formatted point templates once per S2 series."""
    index: list[tuple[str, bool, list[int], list[dict[str, Any] | None]]] = []
    for key, df in sorted(s2_tables.items()):
        avail_raw = df["available_ms"].to_numpy(copy=False).tolist()
        val_raw = df["value"].to_numpy(copy=False).tolist()
        avail_list: list[int] = [int(a) for a in avail_raw]
        pts_list: list[dict[str, Any] | None] = []
        for av, rv in zip(avail_list, val_raw, strict=True):
            val = float(rv)
            if math.isfinite(val):
                pts_list.append(
                    {
                        "available_ms": av,
                        "fetched_ms": av,
                        "updated_ms": av,
                        "value": _s2_value_to_strict_str(val),
                        "source": key,
                    }
                )
            else:
                pts_list.append(None)
        is_sorted = True
        for i in range(len(avail_list) - 1):
            if avail_list[i] > avail_list[i + 1]:
                is_sorted = False
                break
        index.append((key, is_sorted, avail_list, pts_list))
    return index


def _build_s2_context_from_index(
    s2_index: list[tuple[str, bool, list[int], list[dict[str, Any] | None]]],
    as_of_ms: int,
    *,
    max_staleness_ms: int = 120 * HOUR_MS,
    tail_limit: int | None = None,
) -> dict[str, Any]:
    as_of = int(as_of_ms)
    series_out: dict[str, list[dict[str, Any]]] = {}
    for key, is_sorted, avail_list, pts_list in s2_index:
        if is_sorted:
            hi = bisect_right(avail_list, as_of)
            lo = 0 if tail_limit is None or tail_limit <= 0 or hi <= tail_limit else hi - tail_limit
            pts = [p.copy() for p in pts_list[lo:hi] if p is not None]
        else:
            matched = [p for av, p in zip(avail_list, pts_list, strict=True) if av <= as_of]
            if tail_limit is not None and tail_limit > 0 and len(matched) > tail_limit:
                matched = matched[-tail_limit:]
            pts = [p.copy() for p in matched if p is not None]
        series_out[key] = pts
    return {
        "schema_version": "QUANT_S2_SNAPSHOT_V2",
        "as_of_ms": as_of,
        "max_staleness_ms": int(max_staleness_ms),
        "series": series_out,
    }


def _build_s2_context_payload(
    s2_tables: Mapping[str, pd.DataFrame],
    as_of_ms: int,
    *,
    max_staleness_ms: int = 120 * HOUR_MS,
    tail_limit: int | None = None,
) -> dict[str, Any]:
    return _build_s2_context_from_index(
        _build_s2_index(s2_tables),
        as_of_ms,
        max_staleness_ms=max_staleness_ms,
        tail_limit=tail_limit,
    )


def _row_to_bar_tuple(row: Any) -> list[Any]:
    t_ms = int(row.decision_ms)
    trad = bool(
        row.bar_valid
        and row.venue_tradable
        and (not row.hard_ceiling_vetoed)
        and np.isfinite(row.close)
        and float(row.close) > 0.0
    )
    o = float(row.open) if np.isfinite(row.open) and float(row.open) > 0 else 1.0
    h = float(row.high) if np.isfinite(row.high) and float(row.high) > 0 else o
    low_p = float(row.low) if np.isfinite(row.low) and float(row.low) > 0 else o
    c = float(row.close) if np.isfinite(row.close) and float(row.close) > 0 else o
    hi_fix = max(h, o, c)
    lo_fix = min(low_p, o, c)
    tb = float(row.taker_buy_volume) if np.isfinite(row.taker_buy_volume) and float(row.taker_buy_volume) >= 0 else 0.0
    ts = float(row.taker_sell_volume) if np.isfinite(row.taker_sell_volume) and float(row.taker_sell_volume) >= 0 else 0.0
    vol = tb + ts
    qv = float(row.quote_volume) if np.isfinite(row.quote_volume) and float(row.quote_volume) >= 0 else 0.0
    return [
        t_ms - HOUR_MS,
        t_ms,
        _float_to_dec_str(o),
        _float_to_dec_str(hi_fix),
        _float_to_dec_str(lo_fix),
        _float_to_dec_str(c),
        _float_to_dec_str(vol),
        _float_to_dec_str(qv),
        _float_to_dec_str(tb),
        _float_to_dec_str(ts),
        _float_to_dec_str(float(row.rv_5m)) if np.isfinite(row.rv_5m) else None,
        _float_to_dec_str(float(row.up_rv_5m)) if np.isfinite(row.up_rv_5m) else None,
        _float_to_dec_str(float(row.dn_rv_5m)) if np.isfinite(row.dn_rv_5m) else None,
        _float_to_dec_str(float(row.prem_mean)) if np.isfinite(row.prem_mean) else None,
        trad,
        _float_to_dec_str(float(row.gk_5m)) if np.isfinite(row.gk_5m) else None,
    ]


def build_isolated_frames_from_panel(
    panel_1h: pd.DataFrame,
    s2_tables: Mapping[str, pd.DataFrame] | None,
    *,
    symbols: Sequence[str] = MAJORS_3,
    warmup_bars: int = 1440,
    equity_usdt: Decimal | str | int | None = Decimal("5000"),
    filter_specs: Mapping[str, Mapping[str, Decimal | str]] | None = None,
) -> tuple[list[int], list[dict[str, Any]]]:
    """Convert a causal 1h panel into pure-Decimal ABI-V4 frames (1 warmup frame + 1h eval frames)."""
    syms = tuple(symbols)
    syms_set = set(syms)
    d_ms_list = panel_1h["decision_ms"].to_numpy(copy=False).tolist()
    grid = sorted({int(t) for t in d_ms_list})
    if len(grid) <= warmup_bars:
        raise ValueError(f"panel has {len(grid)} hours, requires > warmup_bars={warmup_bars}")

    sym_list = panel_1h["symbol"].to_numpy(copy=False).tolist()
    bar_valid_list = panel_1h["bar_valid"].to_numpy(copy=False).tolist()
    tradable_list = panel_1h["venue_tradable"].to_numpy(copy=False).tolist()
    vetoed_list = panel_1h["hard_ceiling_vetoed"].to_numpy(copy=False).tolist()
    open_list = panel_1h["open"].to_numpy(copy=False).tolist()
    high_list = panel_1h["high"].to_numpy(copy=False).tolist()
    low_list = panel_1h["low"].to_numpy(copy=False).tolist()
    close_list = panel_1h["close"].to_numpy(copy=False).tolist()
    tb_list = panel_1h["taker_buy_volume"].to_numpy(copy=False).tolist()
    ts_list = panel_1h["taker_sell_volume"].to_numpy(copy=False).tolist()
    qv_list = panel_1h["quote_volume"].to_numpy(copy=False).tolist()
    rv_list = panel_1h["rv_5m"].to_numpy(copy=False).tolist()
    up_rv_list = panel_1h["up_rv_5m"].to_numpy(copy=False).tolist()
    dn_rv_list = panel_1h["dn_rv_5m"].to_numpy(copy=False).tolist()
    prem_list = panel_1h["prem_mean"].to_numpy(copy=False).tolist()
    gk_list = panel_1h["gk_5m"].to_numpy(copy=False).tolist()

    dec_cache: dict[float, str | None] = {}
    isfinite = math.isfinite
    fmt_dec = _finite_float_to_dec_str
    by_t: dict[int, dict[str, list[Any]]] = {}
    for i, sym_raw in enumerate(sym_list):
        if sym_raw not in syms_set:
            continue
        t_ms = int(d_ms_list[i])
        c_raw = float(close_list[i])
        c_valid = isfinite(c_raw) and c_raw > 0.0
        trad = bool(
            bar_valid_list[i]
            and tradable_list[i]
            and (not vetoed_list[i])
            and c_valid
        )
        o_raw = float(open_list[i])
        o = o_raw if isfinite(o_raw) and o_raw > 0.0 else 1.0
        h_raw = float(high_list[i])
        h = h_raw if isfinite(h_raw) and h_raw > 0.0 else o
        l_raw = float(low_list[i])
        low_p = l_raw if isfinite(l_raw) and l_raw > 0.0 else o
        c = c_raw if c_valid else o
        hi_fix = max(h, o, c)
        lo_fix = min(low_p, o, c)
        tb_raw = float(tb_list[i])
        tb = tb_raw if isfinite(tb_raw) and tb_raw >= 0.0 else 0.0
        ts_raw = float(ts_list[i])
        ts = ts_raw if isfinite(ts_raw) and ts_raw >= 0.0 else 0.0
        vol = tb + ts
        qv_raw = float(qv_list[i])
        qv = qv_raw if isfinite(qv_raw) and qv_raw >= 0.0 else 0.0
        rv_raw = float(rv_list[i])
        up_raw = float(up_rv_list[i])
        dn_raw = float(dn_rv_list[i])
        prem_raw = float(prem_list[i])
        gk_raw = float(gk_list[i])
        tup = [
            t_ms - HOUR_MS,
            t_ms,
            fmt_dec(o, dec_cache),
            fmt_dec(hi_fix, dec_cache),
            fmt_dec(lo_fix, dec_cache),
            fmt_dec(c, dec_cache),
            fmt_dec(vol, dec_cache),
            fmt_dec(qv, dec_cache),
            fmt_dec(tb, dec_cache),
            fmt_dec(ts, dec_cache),
            fmt_dec(rv_raw, dec_cache) if isfinite(rv_raw) else None,
            fmt_dec(up_raw, dec_cache) if isfinite(up_raw) else None,
            fmt_dec(dn_raw, dec_cache) if isfinite(dn_raw) else None,
            fmt_dec(prem_raw, dec_cache) if isfinite(prem_raw) else None,
            trad,
            fmt_dec(gk_raw, dec_cache) if isfinite(gk_raw) else None,
        ]
        bucket = by_t.get(t_ms)
        if bucket is None:
            by_t[t_ms] = {str(sym_raw): tup}
        else:
            bucket[str(sym_raw)] = tup

    s2_index = _build_s2_index(s2_tables) if s2_tables is not None else None

    eq_str = (
        format(Decimal(str(equity_usdt)), "f")
        if equity_usdt is not None
        else None
    )
    fs_json = (
        {
            s: {fk: str(fv) for fk, fv in fdict.items()}
            for s, fdict in filter_specs.items()
        }
        if filter_specs is not None
        else None
    )

    frames: list[dict[str, Any]] = []
    # Frame 0: cold-start warmup frame covering grid[:warmup_bars]
    warm_times = grid[:warmup_bars]
    warm_end = warm_times[-1]
    warm_bars = {
        s: {"1h": [by_t[t][s] for t in warm_times if s in by_t.get(t, {})]}
        for s in syms
    }
    frames.append(
        {
            "cycle_ms": warm_end,
            "bar_cutoff_ms": warm_end,
            "bars": warm_bars,
            "s2_snapshot": (
                _build_s2_context_from_index(s2_index, warm_end, tail_limit=None)
                if s2_index is not None
                else None
            ),
            "equity_usdt": eq_str,
            "filter_specs": fs_json,
        }
    )

    # Evaluation frames: 1h incremental streaming for grid[warmup_bars:]
    eval_times = grid[warmup_bars:]
    for t_ms in eval_times:
        row_t = by_t.get(t_ms)
        bars_t = {
            s: {"1h": [row_t[s]] if row_t is not None and s in row_t else []}
            for s in syms
        }
        frames.append(
            {
                "cycle_ms": t_ms,
                "bar_cutoff_ms": t_ms,
                "bars": bars_t,
                "s2_snapshot": (
                    _build_s2_context_from_index(s2_index, t_ms, tail_limit=30)
                    if s2_index is not None
                    else None
                ),
                "equity_usdt": eq_str,
                "filter_specs": fs_json,
            }
        )

    return [warm_end, *eval_times], frames
