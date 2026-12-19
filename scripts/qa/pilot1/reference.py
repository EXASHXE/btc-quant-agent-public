"""Read-only J2 extractor. Run only in a subprocess with the pinned research checkout."""

import json
import sys
from dataclasses import fields
from decimal import Decimal as D
from pathlib import Path

import numpy as np
from quant_research.r22 import s2_v22_a2_callbacks as cb
from quant_research.r22 import s2_v22_a2_engine as engine
from quant_research.r22.s2_mech_features import load_feature_cache
from quant_research.r22.s2_v15_exec_tape import build_clock_grid_4h, make_tape_from_dict
from quant_research.r22.s2_v15_short72_contracts import EXIT_SPECS


def load(asset, paths, spec, start, end, stress):
    with np.load(paths["tape"], allow_pickle=False) as src:
        n = np.searchsorted(src["time"], end)
        f = np.searchsorted(src["ft"], end, side="right")
        raw = {
            k: src[k][: (f if k.startswith("f_") or k == "ft" else n)]
            for k in (
                "time",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "m_open",
                "m_high",
                "m_low",
                "m_close",
                "ft",
                "f_funding_rate",
                "f_interval_hours",
            )
        }
    if stress and asset == "BTCUSDT":
        raw["volume"][raw["time"] == 1746100800000] = 1
    tape = make_tape_from_dict(asset, raw)
    assert tape.last_close_ms == end < 1777593600000
    grid = build_clock_grid_4h(tape)
    rows, _ = load_feature_cache(Path(paths["features"]))
    thresholds = spec["signal"]["q40"][asset]
    signals = []
    for i, t in enumerate(grid.time.tolist()):
        if not start <= t < end - spec["dev"]["purge_ms"]:
            continue
        row = rows[i]
        assert row.decision_ms == t and row.perp_close == grid.prior_close_dec[i]
        side = row.features["m1_breakout_dir_12"]
        score = row.features["m1_prior_comp_score"]
        threshold = next(v["q60_threshold"] for v in reversed(thresholds) if v["boundary_ms"] <= t)
        if side and score is not None and score >= threshold:
            signals.append(
                engine.L3Signal(
                    t,
                    int(grid.bar_idx[i]),
                    int(side),
                    EXIT_SPECS[spec["exit_map"][asset].split("_", 1)[1]],
                    grid.atr_4h_dec[i],
                    grid.ch12_high_dec[i],
                    grid.ch12_low_dec[i],
                )
            )
    return tape, signals


def run(tapes, signals, spec, start, lane, cost):
    callbacks = None
    if lane != "P":
        alpha = spec["secondary"]["alpha01"]
        folds = {
            k: cb.ClockRFoldParams(
                **{
                    f.name: D(v[f.name]) if f.name.startswith("const_sync") else v[f.name]
                    for f in fields(cb.ClockRFoldParams)
                }
            )
            for k, v in alpha["folds"].items()
        }
        callbacks = engine.PolicyCallbacks(
            entry=cb.RejectionConfirmEntryPolicy(),
            risk=cb.ClockLevelRRiskPolicy(alpha["mode"], folds),
        )
    # The research diagnostic row casts risk to float. Tap the unmodified allocator
    # return before this lossy conversion, including zero grants and confirmations.
    grants = {}
    original = engine.allocate_batch
    prepare = engine._prepare_entry_request
    keys = {}
    stops = {}

    def capture(**kwargs):
        result = prepare(**kwargs)
        a = kwargs["asset"]
        if kwargs.get("frozen_stop") is None:
            keys[a] = (kwargs["decision_ms"], a)
        stops[keys[a]] = result[0]
        return result

    def allocate(*args):
        result = original(*args)
        for a, g in result.items():
            grants[keys[a]] = g.risk
        return result

    engine.allocate_batch = allocate
    engine._prepare_entry_request = capture
    try:
        result = engine.run_unified_replay(
            tapes,
            signals,
            engine.UnifiedEngineConfig(start_ms=start, adverse=cost == "ADVERSE_PROXY"),
            callbacks=callbacks,
        )
    finally:
        engine.allocate_batch = original
        engine._prepare_entry_request = prepare
    assert result.final_cash == result.final_nav and not result.insolvent
    trades = {
        (tr.ticket.signal.decision_ms, tr.ticket.path.asset): tr.episode for tr in result.trades
    }
    decisions = []
    for r in result.decisions:
        key = (r["ms"], r["asset"])
        ep = trades.get(key)
        deferred = r.get("deferred_until_ms")
        confirm = None
        if deferred:
            confirm = next(
                (reason for reason in r["reasons"] if reason.startswith("E_WAIT_")),
                "E_CONFIRMED_5M",
            )
        decisions.append(
            {
                "origin_ms": key[0],
                "symbol": key[1],
                "side": r["side"],
                "batch_sync_count": r["same_side_batch"],
                "uplift": D(r["target_exact"]) > D(".0175"),
                "deferred_until_ms": deferred,
                "confirmation": confirm,
                "stop_price": stops.get(key),
                "requested_risk_fraction": D(r["target_exact"]),
                "granted_risk": grants.get(key, D(0)),
                "qty": ep.planned_qty if ep else D(0),
                "exit_reason": ep.exit_reason if ep else None,
            }
        )
    postings = [
        {
            "time_ms": p.time_ms,
            "symbol": p.asset,
            "phase": p.phase,
            "qty": p.dq,
            "reference": p.reference,
            "price": p.exec_price,
            "fee": p.fee,
            "funding": p.funding,
            "cash": p.cash_after,
        }
        for p in result.postings
    ]
    return {"decisions": decisions, "postings": postings, "nav": result.final_nav}


def main():
    args = json.load(sys.stdin)
    spec = args["spec"]
    results = []
    for start, end, stress in args["windows"]:
        tapes, signals = {}, {}
        for a, paths in args["files"].items():
            tapes[a], signals[a] = load(a, paths, spec, start, end, stress)
        for lane, cost in args["cases"]:
            results.append(run(tapes, signals, spec, start, lane, cost))
    json.dump(results, sys.stdout, default=str, allow_nan=False)


if __name__ == "__main__":
    main()
