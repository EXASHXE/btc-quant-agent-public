"""Pure-Decimal ABI-V4 bar/S2 payload builders for isolated portfolio parity runs."""

from __future__ import annotations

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


def _build_s2_context_payload(
    s2_tables: Mapping[str, pd.DataFrame],
    as_of_ms: int,
    *,
    max_staleness_ms: int = 120 * HOUR_MS,
    tail_limit: int | None = None,
) -> dict[str, Any]:
    series_out: dict[str, list[dict[str, Any]]] = {}
    for key, df in sorted(s2_tables.items()):
        sub = df.loc[df["available_ms"] <= as_of_ms]
        if tail_limit is not None and len(sub) > tail_limit:
            sub = sub.iloc[-tail_limit:]
        pts: list[dict[str, Any]] = []
        for row in sub.itertuples(index=False):
            av = int(row.available_ms)
            val = float(row.value)
            if not np.isfinite(val):
                continue
            pts.append(
                {
                    "available_ms": av,
                    "fetched_ms": av,
                    "updated_ms": av,
                    "value": _s2_value_to_strict_str(val),
                    "source": key,
                }
            )
        series_out[key] = pts
    return {
        "schema_version": "QUANT_S2_SNAPSHOT_V2",
        "as_of_ms": int(as_of_ms),
        "max_staleness_ms": int(max_staleness_ms),
        "series": series_out,
    }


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
    grid = sorted(int(t) for t in panel_1h["decision_ms"].unique())
    if len(grid) <= warmup_bars:
        raise ValueError(f"panel has {len(grid)} hours, requires > warmup_bars={warmup_bars}")

    by_t: dict[int, dict[str, list[Any]]] = {}
    for row in panel_1h.itertuples(index=False):
        if row.symbol not in syms:
            continue
        by_t.setdefault(int(row.decision_ms), {})[str(row.symbol)] = _row_to_bar_tuple(row)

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
                _build_s2_context_payload(s2_tables, warm_end, tail_limit=None)
                if s2_tables is not None
                else None
            ),
            "equity_usdt": eq_str,
            "filter_specs": fs_json,
        }
    )

    # Evaluation frames: 1h incremental streaming for grid[warmup_bars:]
    eval_times = grid[warmup_bars:]
    for t_ms in eval_times:
        bars_t = {
            s: {"1h": [by_t[t_ms][s]] if s in by_t.get(t_ms, {}) else []}
            for s in syms
        }
        frames.append(
            {
                "cycle_ms": t_ms,
                "bar_cutoff_ms": t_ms,
                "bars": bars_t,
                "s2_snapshot": (
                    _build_s2_context_payload(s2_tables, t_ms, tail_limit=30)
                    if s2_tables is not None
                    else None
                ),
                "equity_usdt": eq_str,
                "filter_specs": fs_json,
            }
        )

    return [warm_end, *eval_times], frames
