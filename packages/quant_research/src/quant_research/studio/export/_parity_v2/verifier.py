"""Offline 0-diff parity, restart equivalence, and catastrophe-SL verifiers for ABI-V4 portfolios."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from quant_core.portfolio_v2 import CatastropheStopSpecV2

from ...data.market import file_hash
from ...sdk.plugins.spack2_portfolio import (
    compute_spack2_portfolio_weights,
    get_finalist_portfolio_params,
)
from .. import _resolve_quant_core_src, isolated_portfolio
from .frames import build_isolated_frames_from_panel, load_s2_tables_for_export
from .stops import AnchoredStopEpisodeState, advance_anchored_episode_stop


def _audit_decisions_parity(
    decisions_cont: Sequence[Mapping[str, Any]],
    manifest_doc: Mapping[str, Any],
    c: Any,
    w_res: np.ndarray,
    ms_to_idx: Mapping[int, int],
) -> dict[str, Any]:
    """Audit exact 0-diff weight parity, zero-tolerance caps, and anchored catastrophe-SL triggers."""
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

    return {
        "nonzero_bars": nonzero_bars,
        "weight_diff_count": len(weight_diffs),
        "max_weight_diff": str(max_weight_diff),
        "weight_diffs_sample": weight_diffs[:5],
        "max_gross_observed": str(max_gross_observed),
        "max_leg_observed": str(max_leg_observed),
        "anchored_episode_count": anchored_episode_count,
        "catastrophe_stop_trigger_count": len(stop_triggers),
        "catastrophe_stop_triggers_sample": stop_triggers[:5],
        "fresh_stop_trigger_count": len(fresh_stop_triggers),
    }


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
    audit = _audit_decisions_parity(decisions_cont, manifest_doc, c, w_res, ms_to_idx)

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
        **audit,
        "restart_checkpoints": restart_checkpoints,
        "restart_diff_count": restart_diff_count,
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
