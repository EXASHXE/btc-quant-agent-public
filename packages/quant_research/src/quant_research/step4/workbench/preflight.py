"""Fail closed at the boundary between screening and exact replay."""

from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from ..universe import assert_dev_24_symbol
from .composable import weights
from .hygiene import load_checkpoint, save_checkpoint
from .panel_store import CLOCK_MS, check_window


def run_preflight_checks(
    strategy,
    panel,
    *,
    sparse_schedule=None,
    checkpoint=None,
    binding=None,
    probe=weights,
    panel_probe=None,
):
    check_window(panel.window)
    t = panel.decision_ms
    step = CLOCK_MS[strategy.decision_clock]
    if (
        panel.clock != strategy.decision_clock
        or not len(t)
        or not np.array_equal(
            t, np.arange(-(-panel.window[0] // step) * step, panel.window[1], step)
        )
    ):
        raise ValueError("clock mismatch")
    for sym, row in panel.decision.items():
        assert_dev_24_symbol(sym)
        if (row["available_ms"] > t).any() or not np.array_equal(row["decision_ms"], t):
            raise ValueError("future publication")

    def signals(source):
        if panel_probe is not None:
            return panel_probe(strategy, source)
        return probe(strategy, source.decision)

    baseline = signals(panel)
    for sym, a in baseline.items():
        if sym not in panel.decision or a.shape != t.shape or not np.isfinite(a).all():
            raise ValueError("bad targets")
    if sparse_schedule is not None:
        if not np.isin(sparse_schedule, t).all():
            raise ValueError("clock mismatch")
        omitted = ~np.isin(t, sparse_schedule)
        for a in baseline.values():
            if np.any(omitted & ((a != 0) | (np.diff(a, prepend=0) != 0))):
                raise ValueError("clock omitted intent")
    for cut in np.unique(np.linspace(0, len(t) - 1, 5, dtype=int)[:-1]):

        def perturb(name, a, cut=cut):
            if name in ("decision_ms", "available_ms"):
                return a
            b = a.copy()
            b[cut + 1 :] = b[cut + 1 :] * 1.37 + 1
            return b

        changed = replace(
            panel,
            decision={
                s: {k: perturb(k, v) for k, v in row.items()} for s, row in panel.decision.items()
            },
            execution={
                s: dict(row, next_5m_vol=np.zeros_like(row["next_5m_vol"]))
                for s, row in panel.execution.items()
            },
        )
        test = signals(changed)
        if test.keys() != baseline.keys() or any(
            not np.array_equal(a[: cut + 1], test[s][: cut + 1]) for s, a in baseline.items()
        ):
            raise ValueError("PIT future perturbation changed targets")
    if checkpoint is not None:
        load_checkpoint(checkpoint, binding)
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / "test"
        key = {"capital": 500, "cost": 10, "config": "test", "code": 1, "data": panel.fingerprint}
        save_checkpoint(path, key, {})
        for field in key:
            try:
                load_checkpoint(path, {**key, field: None})
            except ValueError:
                continue
            raise ValueError("stale checkpoint accepted")
    return {"status": "PASS", "decisions": len(t)}


def replay_probe(strategy, panel, inputs, tape, capital, schedule=None):
    """Compare emitted intentions on independent evolving account paths."""
    from copy import deepcopy

    import pandas as pd

    from ..lanes.common import V2ReplayConfig, simulate_v2_replay
    from .sdk import adapt_to_v2_policy

    start, end = panel.window
    stop = min(end, start + 62 * 86400000)
    clock = CLOCK_MS[panel.clock]
    dense = panel.decision_ms[panel.decision_ms < stop]
    cfg = V2ReplayConfig(
        "probe",
        "probe",
        "ECONOMIC",
        float(capital),
        start,
        stop,
        decision_clock_ms=clock,
        require_terminal_flat=False,
    )

    def run(data, prepared, axis):
        spec = deepcopy(strategy)
        decide, safety = adapt_to_v2_policy(spec, panel)
        return simulate_v2_replay(
            cfg,
            **data,
            prepared_tape=prepared,
            decision_timestamps_ms=axis,
            decide=decide,
            safety_decide=safety,
            model_ref=getattr(spec, "model_ref", None),
        ).intents

    base = run(inputs, tape, dense)
    if schedule is not None:
        sparse = run(inputs, tape, schedule)
        if not base.equals(sparse):
            raise ValueError("clock omitted intent or changed state")
    cut = int(dense[len(dense) // 2])
    changed = {}
    for s, df in inputs["raw_5m_perp_by_symbol"].items():
        if df.empty:
            changed[s] = df
            continue
        df = df.loc[df.open_ms < stop].copy()
        df.loc[df.open_ms == cut + 300000, "volume"] = 0.0
        df.loc[df.open_ms > cut, ["open", "high", "low", "close"]] *= 1.05
        changed[s] = df
    after = run({**inputs, "raw_5m_perp_by_symbol": changed}, None, dense)

    def prefix(frame):
        return frame.loc[frame.decision_ms <= cut] if len(frame) else pd.DataFrame()

    left, right = prefix(base), prefix(after)
    if (len(left) or len(right)) and not left.equals(right):
        raise ValueError("PIT replay changed prior intents")
    return {"status": "PASS", "sampled_decisions": len(dense)}
