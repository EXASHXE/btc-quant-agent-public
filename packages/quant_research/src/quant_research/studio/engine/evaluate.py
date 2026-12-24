"""Prepare one market per batch group and evaluate independent specifications."""

import math
from pathlib import Path

import pandas as pd

from ...step4.workbench.panel_store import CLOCK_MS
from ...step4.workbench.sdk import adapt_to_v2_policy
from ..data import MAJORS_3
from ..data.market import admit, reference_panel
from ..data.panel import load_panel
from ..sdk import ComposableStrategy
from ..sdk.batch1_abc import BATCH1_ABC_CATALOG, BATCH1_ABC_ROTATION
from ..sdk.reference import CATALOG, reference
from ..sdk.swarm_r1 import SWARM_R1_CATALOG, SWARM_R1_NEEDS_24_CONTEXT
from ..sdk.swarm_r2 import SWARM_R2_CATALOG, SWARM_R2_NEEDS_24_CONTEXT
from ..sdk.swarm_r2b import SWARM_R2B_CATALOG, SWARM_R2B_NEEDS_24_CONTEXT
from .audit import exit_pairs, statistics
from .capital import CAPITAL_ROLES, DEFAULT_CAPITALS
from .replay import prepare, replay
from .screen import screen

STAGES = ("L1_vector", "L2_shift_left", "L3_fast", "L3_audit")


def market_key(spec):
    name = spec.get("strategy", "template")
    is_swarm = name in SWARM_R1_CATALOG or name in SWARM_R2_CATALOG or name in SWARM_R2B_CATALOG
    return (
        tuple(spec.get("symbols", MAJORS_3)),
        tuple(spec["window"]),
        spec.get("clock", "1h"),
        name in CATALOG,
        name.endswith("B1")
        or name in BATCH1_ABC_ROTATION
        or name in SWARM_R1_NEEDS_24_CONTEXT
        or name in SWARM_R2_NEEDS_24_CONTEXT
        or name in SWARM_R2B_NEEDS_24_CONTEXT,
        spec["stage"] in STAGES[2:],
        tuple(spec.get("feeds", ())),
        name in BATCH1_ABC_CATALOG or is_swarm,
        is_swarm,
    )


def market(spec, cache, reference_root=None):
    symbols, window, clock, frozen, rotation, exact, feeds, extended, swarm = market_key(spec)
    admit(symbols, window, cache)
    if frozen and (not reference_root or not exact or clock != "1h" or feeds):
        raise ValueError("reference replay requires the frozen panel cache and an exact stage")
    panel = (
        reference_panel(reference_root, symbols, window, rotation, extended=extended, swarm=swarm)
        if frozen
        else load_panel(symbols, clock, window, cache, feeds)
    )
    return panel, prepare(symbols, window, cache) if exact else None


def evaluate(spec, shared, output, strategy=None):
    panel, tape = shared
    stage = spec["stage"]
    cap = float(spec.get("capital", 1000))
    cost = float(spec.get("cost", 10))
    funding = float(spec.get("funding", 1))
    if not (
        cap > 0 and cost >= 0 and funding >= 1 and all(map(math.isfinite, (cap, cost, funding)))
    ):
        raise ValueError("invalid scenario")
    name = spec.get("strategy", "template")
    params = spec.get("params", {})
    if strategy is None and name in CATALOG:
        policy = reference(
            name, panel, spec["window"], cap, params, symbols=spec.get("symbols", MAJORS_3)
        )
    else:
        if strategy is None:
            if name != "template":
                raise ValueError("unknown strategy")
            strategy = ComposableStrategy(decision_clock=panel.clock, **params)
        if strategy.decision_clock != panel.clock:
            raise ValueError("strategy clock mismatch")
        if stage in STAGES[:2]:
            return screen(
                panel, strategy, stage, cap, cost, capitals=spec.get("capitals", DEFAULT_CAPITALS)
            )
        decide, safety = adapt_to_v2_policy(strategy, panel)
        policy = {
            "decide": decide,
            "safety_decide": safety,
            "decision_timestamps_ms": panel.decision_ms,
            "decision_clock_ms": CLOCK_MS[panel.clock],
            "model_ref": getattr(strategy, "model_ref", None),
        }
    if stage not in STAGES[2:]:
        raise ValueError(stage)
    arms = "EGOX" if stage == "L3_audit" else spec.get("arms", "EX")
    if "stress_arm" in spec:
        arms = spec["stress_arm"]
        if arms not in ("E", "X"):
            raise ValueError("stress_arm must be E or X")
    results, bridge, stats = replay(
        tape,
        policy,
        spec.get("run_id", name),
        cap,
        arms=arms,
        cost=cost,
        funding=funding,
        shift=spec.get("shift", 0),
        output=output,
    )
    accounts = {}
    for arm, res in results.items():
        if spec.get("exit_pairs") and arm in "EX":
            if name != "SYS-A1":
                raise ValueError("168h pairs require SYS-A1")
            pd.DataFrame(exit_pairs(res, tape, cost)).to_parquet(
                Path(output) / f"{arm}_exits.parquet", index=False
            )
        accounts[arm] = {
            "summary": dict(res.summary, capital_role=CAPITAL_ROLES.get(cap, "custom")),
            "risk": stats[arm],
            "verdict": res.verdict,
            "valid": res.replay_valid and res.positions_end.empty and res.violations.empty,
            "reconciliation": res.reconciliation,
            **statistics(res, spec.get("trials")),
        }
    return {"accounts": accounts, "bridge": bridge}
