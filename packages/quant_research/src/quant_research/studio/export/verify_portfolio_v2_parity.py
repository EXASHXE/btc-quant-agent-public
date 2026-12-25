"""Offline 0-diff parity, restart equivalence, and catastrophe-SL verifier for ABI-V4 portfolios."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

if importlib.util.find_spec("quant_core") is None:
    _core_src = Path(__file__).resolve().parents[5] / "quant_core" / "src"
    if _core_src.is_dir() and str(_core_src) not in sys.path:
        sys.path.insert(0, str(_core_src))

from quant_core.plugins.sp2_portfolio_core import format_feature_decimal_lossless
from quant_core.portfolio_v2 import CatastropheStopSpecV2

from ..data import MAJORS_3
from ..data.exogenous import HOUR_MS, admit_exogenous_manifest
from ..data.market import file_hash, reference_panel
from ..sdk.plugins.spack2_portfolio import (
    compute_spack2_portfolio_weights,
    get_finalist_portfolio_params,
)
from . import _resolve_quant_core_src, export_portfolio_v2, isolated_portfolio


def _float_to_dec_str(val: float | None) -> str | None:
    if val is None:
        return None
    return format_feature_decimal_lossless(float(val))


@dataclass
class AnchoredStopEpisodeState:
    """Continuous-episode weighted-avg-entry & non-loosening catastrophe stop state (F1)."""

    prev_weight: Decimal = Decimal("0")
    prev_qty: Decimal = Decimal("0")
    entry_px: Decimal | None = None
    anchored_stop_px: Decimal | None = None


def advance_anchored_episode_stop(
    state: AnchoredStopEpisodeState,
    *,
    weight: Decimal,
    ref_px: Decimal,
    leverage: Decimal,
    catastrophe_stop: CatastropheStopSpecV2,
    entry_stop_override: Decimal | None = None,
    atr_24h: Decimal | None = None,
) -> tuple[Decimal | None, Decimal | None, bool]:
    """Update continuous-episode anchored non-loosening stop for one symbol bar.

    - Opens at entry (or sign flip) using ``entry_stop_override`` (or ``catastrophe_stop.compute_stop_price``).
    - Holds without artificial hourly trailing/tightening toward current market price.
    - Updates weighted-average entry on same-side adds and tightens ONLY when the
      weighted-avg-entry liquidation safety cap requires tightening (never loosens).

    Returns ``(entry_px, anchored_stop_px, opened_new_episode)``.
    """
    if weight == Decimal("0"):
        state.prev_weight = Decimal("0")
        state.prev_qty = Decimal("0")
        state.entry_px = None
        state.anchored_stop_px = None
        return None, None, False

    side = 1 if weight > Decimal("0") else -1
    eff_lev = max(Decimal("1"), leverage)
    qty = abs(weight) / ref_px
    same_side = (state.prev_weight > Decimal("0") and side == 1) or (
        state.prev_weight < Decimal("0") and side == -1
    )

    opened_new = False
    if not same_side or state.entry_px is None or state.anchored_stop_px is None:
        state.entry_px = ref_px
        state.prev_qty = qty
        state.anchored_stop_px = (
            entry_stop_override
            if entry_stop_override is not None
            else catastrophe_stop.compute_stop_price(
                side=side,
                reference_px=ref_px,
                atr_24h=atr_24h,
                leverage=eff_lev,
            )
        )
        opened_new = True
    else:
        if qty > state.prev_qty:
            state.entry_px = (
                state.prev_qty * state.entry_px + (qty - state.prev_qty) * ref_px
            ) / qty
        state.prev_qty = qty
        entry_cap_stop = catastrophe_stop.compute_stop_price(
            side=side,
            reference_px=state.entry_px,
            atr_24h=None,
            leverage=eff_lev,
        )
        if side == 1:
            state.anchored_stop_px = max(state.anchored_stop_px, entry_cap_stop)
        else:
            state.anchored_stop_px = min(state.anchored_stop_px, entry_cap_stop)

    state.prev_weight = weight
    return state.entry_px, state.anchored_stop_px, opened_new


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


def verify_portfolio_v2_parity(
    output_dir: str | Path,
    strategy_id: str,
    panel_1h: pd.DataFrame,
    *,
    exogenous_root: str | Path | None = None,
    exogenous_data: Mapping[str, pd.DataFrame] | None = None,
    quant_core_path: str | Path | None = None,
    warmup_bars: int = 1440,
    capital_usdt: float | None = 5000.0,
    restart_offsets: Sequence[int] = (),
    min_notional_buffer: float | None = None,
    preloaded_s2_tables: Mapping[str, pd.DataFrame] | None = None,
    precomputed_frames: tuple[Sequence[int], Sequence[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Verify exact 0-diff parity (common-signal or explicit-capital), restart equivalence,
    zero-tolerance caps, and 0 continuous-episode anchored catastrophe-SL triggers."""
    core_src = _resolve_quant_core_src(quant_core_path)
    root = Path(output_dir).resolve()
    manifest_path = root / "candidate_manifest.json"
    manifest_doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    artifact_path = root / manifest_doc["plugin_module"]
    if file_hash(artifact_path) != manifest_doc["artifact_sha256"]:
        raise ValueError("artifact_sha256 drift prior to parity check")

    # 1. Research reference weights (common-signal when capital_usdt is None)
    r_params = get_finalist_portfolio_params(
        strategy_id,
        capital_usdt=capital_usdt,
        min_notional_buffer=min_notional_buffer,
    )
    if exogenous_data is not None:
        r_params["exogenous_data"] = dict(exogenous_data)
    elif exogenous_root is not None:
        r_params["exogenous_root"] = str(exogenous_root)

    c, w_res, _, meta = compute_spack2_portfolio_weights(
        "SPACK2-PORTFOLIO", panel_1h, r_params, capital_usdt=capital_usdt
    )
    ms_to_idx = {int(t): i for i, t in enumerate(c.decision_ms)}

    # 2. Build (or reuse) pure-Decimal ABI-V4 frames and execute in isolated `python -I -S -B`
    equity_dec = Decimal(repr(float(capital_usdt))) if capital_usdt is not None else None
    if precomputed_frames is not None:
        decision_times = [int(t) for t in precomputed_frames[0]]
        frames = list(precomputed_frames[1])
    else:
        s2_tables = (
            preloaded_s2_tables
            if preloaded_s2_tables is not None
            else load_s2_tables_for_export(
                exogenous_root=exogenous_root, exogenous_data=exogenous_data
            )
        )
        decision_times, frames = build_isolated_frames_from_panel(
            panel_1h,
            s2_tables,
            symbols=tuple(manifest_doc["symbols"]),
            warmup_bars=warmup_bars,
            equity_usdt=equity_dec,
        )

    restart_idxs = (
        sorted({int(i) for i in restart_offsets if 0 <= int(i) < len(frames)})
        if restart_offsets
        else []
    )
    if precomputed_frames is not None:
        mode_id = "common_signal" if capital_usdt is None else f"explicit_{capital_usdt:g}"
        iso_rep = isolated_portfolio(
            root,
            core_src,
            {
                "frames": frames,
                "runs": [
                    {
                        "run_id": mode_id,
                        "equity_usdt": (
                            format(equity_dec, "f") if equity_dec is not None else None
                        ),
                        "restart_at_indices": restart_idxs,
                        "verify_restart_equivalence": bool(restart_idxs),
                    }
                ],
            },
            timeout=300,
        )
        run_rep = iso_rep["runs"][mode_id]
        rep_cont = {"isolated": iso_rep["isolated"], **run_rep}
    else:
        rep_cont = isolated_portfolio(
            root,
            core_src,
            {
                "frames": frames,
                "restart_at_indices": restart_idxs,
                "verify_restart_equivalence": bool(restart_idxs),
            },
            timeout=300,
        )
    decisions_cont = rep_cont["decisions"]
    assert len(decisions_cont) == len(decision_times)

    # 3. Exact 0-diff parity vs Research + zero-tolerance caps + continuous-episode Catastrophe-SL audit
    max_weight_diff = Decimal("0")
    weight_diffs: list[dict[str, Any]] = []
    max_gross_observed = Decimal("0")
    max_leg_observed = Decimal("0")
    nonzero_bars = 0
    stop_triggers: list[dict[str, Any]] = []
    fresh_stop_triggers: list[dict[str, Any]] = []
    anchored_episode_count = 0

    max_gross_cap = Decimal(manifest_doc["execution_profile"]["max_gross_leverage"])
    max_leg_cap = Decimal(manifest_doc["execution_profile"]["max_leg_leverage"])
    cat_stop = CatastropheStopSpecV2.from_mapping(manifest_doc["catastrophe_stop"])
    ep_states: dict[str, AnchoredStopEpisodeState] = {
        sym: AnchoredStopEpisodeState() for sym in manifest_doc["symbols"]
    }

    for dec in decisions_cont:
        t_ms = int(dec["decision_ms"])
        r_idx = ms_to_idx[t_ms]
        bar_weights = {sym: Decimal(dec["target_weights"][sym]) for sym in manifest_doc["symbols"]}
        gross = sum((abs(w) for w in bar_weights.values()), Decimal("0"))
        bar_active = False

        for sym in manifest_doc["symbols"]:
            j = c.sym_to_idx[sym]
            rw_f = float(w_res[r_idx, j])
            rw = Decimal(repr(rw_f)) if rw_f != 0.0 else Decimal("0")
            pw = bar_weights[sym]
            diff = abs(rw - pw)
            max_weight_diff = max(max_weight_diff, diff)
            if diff != Decimal("0"):
                weight_diffs.append(
                    {"decision_ms": t_ms, "symbol": sym, "research": str(rw), "plugin": str(pw)}
                )
            abs_pw = abs(pw)
            max_leg_observed = max(max_leg_observed, abs_pw)
            if abs_pw > max_leg_cap:
                raise ValueError(f"Leg leverage breach {sym}={pw} > {max_leg_cap} at {t_ms}")
            if pw != Decimal("0"):
                bar_active = True

            close_f = float(c.close[r_idx, j])
            if pw == Decimal("0"):
                advance_anchored_episode_stop(
                    ep_states[sym],
                    weight=Decimal("0"),
                    ref_px=Decimal("1"),
                    leverage=Decimal("1"),
                    catastrophe_stop=cat_stop,
                )
                continue

            stop_str = dec["catastrophe_stops"].get(sym)
            if stop_str is None:
                raise ValueError(f"Missing catastrophe_stop for active {sym} at {t_ms}")
            prop_stop_px = Decimal(stop_str)

            if not np.isfinite(close_f) or close_f <= 0.0:
                continue
            ref_px = Decimal(repr(close_f))
            entry_px, anchored_stop_px, opened_new = advance_anchored_episode_stop(
                ep_states[sym],
                weight=pw,
                ref_px=ref_px,
                leverage=max(Decimal("1"), gross),
                catastrophe_stop=cat_stop,
                entry_stop_override=prop_stop_px,
            )
            if opened_new:
                anchored_episode_count += 1
            assert entry_px is not None and anchored_stop_px is not None

            # Audit BOTH anchored continuous-episode stop & fresh proposal against next 1h bar high/low
            if (r_idx + 1) < len(c.decision_ms):
                nxt_low = float(c.low[r_idx + 1, j])
                nxt_high = float(c.high[r_idx + 1, j])
                if pw > Decimal("0") and np.isfinite(nxt_low):
                    nl = Decimal(repr(nxt_low))
                    if nl <= anchored_stop_px:
                        stop_triggers.append(
                            {
                                "decision_ms": t_ms,
                                "symbol": sym,
                                "side": "LONG",
                                "entry_px": str(entry_px),
                                "anchored_stop": str(anchored_stop_px),
                                "next_low": str(nl),
                            }
                        )
                    if nl <= prop_stop_px:
                        fresh_stop_triggers.append(
                            {
                                "decision_ms": t_ms,
                                "symbol": sym,
                                "side": "LONG",
                                "stop": str(prop_stop_px),
                                "next_low": str(nl),
                            }
                        )
                if pw < Decimal("0") and np.isfinite(nxt_high):
                    nh = Decimal(repr(nxt_high))
                    if nh >= anchored_stop_px:
                        stop_triggers.append(
                            {
                                "decision_ms": t_ms,
                                "symbol": sym,
                                "side": "SHORT",
                                "entry_px": str(entry_px),
                                "anchored_stop": str(anchored_stop_px),
                                "next_high": str(nh),
                            }
                        )
                    if nh >= prop_stop_px:
                        fresh_stop_triggers.append(
                            {
                                "decision_ms": t_ms,
                                "symbol": sym,
                                "side": "SHORT",
                                "stop": str(prop_stop_px),
                                "next_high": str(nh),
                            }
                        )

        max_gross_observed = max(max_gross_observed, gross)
        if gross > max_gross_cap:
            raise ValueError(f"Zero-tolerance gross breach {gross} > {max_gross_cap} at {t_ms}")
        if bar_active:
            nonzero_bars += 1

    # 4. Mid-run StrategyStateV2.to_json()/from_json() restart equivalence telemetry
    restart_diff_count = int(rep_cont.get("restart_diff_count", 0))
    restart_checkpoints = list(rep_cont.get("restart_checkpoints", ()))

    return {
        "strategy_id": strategy_id,
        "signal_mode": "common_signal" if capital_usdt is None else f"explicit_{capital_usdt:g}",
        "capital_usdt": capital_usdt,
        "spec_sha256": manifest_doc["spec_sha256"],
        "artifact_sha256": manifest_doc["artifact_sha256"],
        "manifest_sha256": file_hash(manifest_path),
        "isolated": bool(rep_cont["isolated"]),
        "warmup_bars": warmup_bars,
        "eval_decisions": len(decisions_cont),
        "nonzero_bars": nonzero_bars,
        "weight_diff_count": len(weight_diffs),
        "max_weight_diff": str(max_weight_diff),
        "weight_diffs_sample": weight_diffs[:5],
        "max_gross_observed": str(max_gross_observed),
        "max_leg_observed": str(max_leg_observed),
        "restart_checkpoints": restart_checkpoints,
        "restart_diff_count": restart_diff_count,
        "anchored_episode_count": anchored_episode_count,
        "catastrophe_stop_trigger_count": len(stop_triggers),
        "catastrophe_stop_triggers_sample": stop_triggers[:5],
        "fresh_stop_trigger_count": len(fresh_stop_triggers),
        "research_meta": meta,
    }


def verify_portfolio_v2_parity_modes(
    output_dir: str | Path,
    strategy_id: str,
    panel_1h: pd.DataFrame,
    *,
    capital_modes: Sequence[float | None] = (None, 5000.0, 500.0),
    exogenous_root: str | Path | None = None,
    exogenous_data: Mapping[str, pd.DataFrame] | None = None,
    quant_core_path: str | Path | None = None,
    warmup_bars: int = 1440,
    restart_offsets: Sequence[int] = (),
    min_notional_buffer: float | None = None,
    preloaded_s2_tables: Mapping[str, pd.DataFrame] | None = None,
    precomputed_frames: tuple[Sequence[int], Sequence[dict[str, Any]]] | None = None,
    max_workers: int = 1,
) -> dict[str, dict[str, Any]]:
    """Verify exact 0-diff parity across common-signal (None) and explicit-capital tiers."""
    root = Path(output_dir).resolve()
    manifest_doc = json.loads((root / "candidate_manifest.json").read_text(encoding="utf-8"))
    s2_tables = (
        preloaded_s2_tables
        if preloaded_s2_tables is not None
        else load_s2_tables_for_export(
            exogenous_root=exogenous_root, exogenous_data=exogenous_data
        )
    )
    shared_frames = (
        precomputed_frames
        if precomputed_frames is not None
        else build_isolated_frames_from_panel(
            panel_1h,
            s2_tables,
            symbols=tuple(manifest_doc["symbols"]),
            warmup_bars=warmup_bars,
            equity_usdt=None,
        )
    )

    def _run_mode(cap: float | None) -> tuple[str, dict[str, Any]]:
        label = "common_signal" if cap is None else f"explicit_{cap:g}"
        rep = verify_portfolio_v2_parity(
            output_dir,
            strategy_id,
            panel_1h,
            exogenous_root=exogenous_root,
            exogenous_data=exogenous_data,
            quant_core_path=quant_core_path,
            warmup_bars=warmup_bars,
            capital_usdt=cap,
            restart_offsets=restart_offsets,
            min_notional_buffer=min_notional_buffer,
            preloaded_s2_tables=s2_tables,
            precomputed_frames=shared_frames,
        )
        return label, rep

    workers = max(1, min(int(max_workers), len(capital_modes))) if capital_modes else 1
    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return dict(pool.map(_run_mode, capital_modes))
    return dict(_run_mode(cap) for cap in capital_modes)


def _parse_capital_arg(raw: str) -> float | None:
    if raw.strip().lower() in ("none", "common", "common_signal"):
        return None
    return float(raw)


def main() -> None:
    parser = argparse.ArgumentParser(description="Export and verify ABI-V4 3M portfolio parity.")
    parser.add_argument("strategy_id", choices=["SP2_DEFENSIVE_RB5_R1B_3M", "SP2_BALANCED_RB5_R1B_3M"])
    parser.add_argument("output")
    parser.add_argument("--ref-root", required=True)
    parser.add_argument("--exogenous-root", required=True)
    parser.add_argument("--quant-core-path")
    parser.add_argument("--start-ms", type=int, default=1_704_067_200_000)  # 2024-01-01
    parser.add_argument("--end-ms", type=int, default=1_711_929_600_000)    # 2024-04-01
    parser.add_argument("--warmup-bars", type=int, default=1440)
    parser.add_argument(
        "--capital",
        default="5000",
        help="Capital tier in USDT (e.g. 5000, 500) or 'none' for common-signal.",
    )
    parser.add_argument(
        "--all-modes",
        action="store_true",
        help="Verify common-signal (None) AND explicit-capital ($5,000, $500) parity.",
    )
    args = parser.parse_args()

    export_portfolio_v2(
        args.strategy_id,
        args.output,
        quant_core_path=args.quant_core_path,
        exogenous_root=args.exogenous_root,
    )
    panel = reference_panel(
        Path(args.ref_root),
        MAJORS_3,
        (args.start_ms, args.end_ms),
        False,
        extended=True,
        swarm=True,
    )
    panel = panel.loc[panel["decision_ms"] >= args.start_ms].reset_index(drop=True)
    if args.all_modes:
        report: Any = verify_portfolio_v2_parity_modes(
            args.output,
            args.strategy_id,
            panel,
            capital_modes=(None, 5000.0, 500.0),
            exogenous_root=args.exogenous_root,
            quant_core_path=args.quant_core_path,
            warmup_bars=args.warmup_bars,
            restart_offsets=(100, 250),
        )
    else:
        report = verify_portfolio_v2_parity(
            args.output,
            args.strategy_id,
            panel,
            exogenous_root=args.exogenous_root,
            quant_core_path=args.quant_core_path,
            warmup_bars=args.warmup_bars,
            capital_usdt=_parse_capital_arg(args.capital),
            restart_offsets=(100, 250),
        )
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
