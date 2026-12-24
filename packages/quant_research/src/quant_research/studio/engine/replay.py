"""One event engine, with bounded exact traces for either live-policy arm or the full bridge."""

from contextlib import ExitStack
from dataclasses import fields, replace
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from ...step4.lanes.common import (
    V2ReplayConfig,
    prepare_market_tape,
    run_attribution_bridge_replay,
    simulate_v2_replay,
)
from ..data.market import inputs, reference_panel
from ..sdk.market_rules import build_approximate_market_rules, build_scenario_margin_schedules
from ..sdk.reference import reference

TABLES = (
    "intents",
    "attempts",
    "rejections",
    "fills",
    "funding_events",
    "settlements",
    "episodes",
    "positions_end",
    "risk_5m",
    "hourly_mtm",
    "violations",
)


def prepare(symbols, window, cache=None):
    raw = inputs(symbols, window, cache)
    perp = raw["raw_5m_perp_by_symbol"]
    tape = prepare_market_tape(
        raw_5m_perp_by_symbol=perp, raw_5m_mark_by_symbol=raw["raw_5m_mark_by_symbol"]
    )
    return dict(
        raw,
        prepared_tape=tape,
        rule_schedule=build_approximate_market_rules(perp),
        margin_schedules=build_scenario_margin_schedules(perp),
        authorized_start_ms=window[0],
        authorized_end_ms=window[1],
    )


def historical(name, root, symbols, window, capital, params=None):
    from ..sdk.batch1_abc import BATCH1_ABC_CATALOG, BATCH1_ABC_ROTATION
    from ..sdk.swarm_r1 import SWARM_R1_CATALOG, SWARM_R1_NEEDS_24_CONTEXT
    from ..sdk.swarm_r2 import SWARM_R2_CATALOG, SWARM_R2_NEEDS_24_CONTEXT
    from ..sdk.swarm_r2b import SWARM_R2B_CATALOG, SWARM_R2B_NEEDS_24_CONTEXT

    is_swarm = name in SWARM_R1_CATALOG or name in SWARM_R2_CATALOG or name in SWARM_R2B_CATALOG
    panel = reference_panel(
        root,
        symbols,
        window,
        name.endswith("B1")
        or name in BATCH1_ABC_ROTATION
        or name in SWARM_R1_NEEDS_24_CONTEXT
        or name in SWARM_R2_NEEDS_24_CONTEXT
        or name in SWARM_R2B_NEEDS_24_CONTEXT,
        extended=name in BATCH1_ABC_CATALOG or is_swarm,
        swarm=is_swarm,
    )
    return reference(name, panel, window, capital, params, symbols=symbols)


class Traces(ExitStack):
    """One writer per arm. Empty evidence is represented explicitly."""

    def __init__(self, root=None):
        super().__init__()
        self.root = Path(root) if root else None
        if self.root:
            self.root.mkdir(parents=True, exist_ok=True)
        self.writers = {}
        self.stats = {}

    def __call__(self, account, frame):
        arm = account.rsplit(":", 2)[1]
        s = self.stats.setdefault(
            arm,
            {
                "rows": 0,
                "peak": float(frame.close_equity_usdt.iloc[0]),
                "max_drawdown": 0.0,
                "max_peak_dd_pct": 0.0,
            },
        )
        eq = frame.close_equity_usdt.to_numpy()
        peak = np.maximum.accumulate(np.maximum(s["peak"], eq))
        s.update(
            rows=s["rows"] + len(frame),
            peak=float(peak[-1]),
            # Same adverse numerator and inclusive close high-water mark as R2.
            max_peak_dd_pct=max(
                s["max_peak_dd_pct"], float((frame.adverse_dd_usdt.to_numpy() / peak).max())
            ),
            max_drawdown=max(s["max_drawdown"], float((peak - eq).max())),
        )
        if self.root:
            table = pa.Table.from_pandas(frame, preserve_index=False)
            if arm not in self.writers:
                self.writers[arm] = self.enter_context(
                    pq.ParquetWriter(self.root / f"{arm}_risk_5m.parquet", table.schema)
                )
            self.writers[arm].write_table(table)


def replay(
    prepared, policy, run_id, capital, *, arms="EX", cost=10.0, funding=1.0, shift=0, output=None
):
    if arms not in ("E", "X", "EX", "EGOX"):
        raise ValueError("invalid arm selection")
    kw = dict(
        prepared,
        **policy,
        run_id=run_id,
        initial_capital_usdt=capital,
        cost_bp_per_side=cost,
        adverse_funding_mult=funding,
        funding_boundary_shift_ms=shift,
    )
    bridge = None
    with Traces(output) as sink:
        kw["prepared_tape"] = replace(prepared["prepared_tape"], _risk_sink=sink)
        for a in arms:
            sink.stats[a] = {
                "rows": 0,
                "peak": capital,
                "max_drawdown": 0.0,
                "max_peak_dd_pct": 0.0,
            }
        if arms == "EGOX":
            b = run_attribution_bridge_replay(**kw)
            results = {a: getattr(b, "arm_" + a) for a in arms}
            bridge = {
                k: getattr(b, k)
                for k in (
                    "omission_usdt",
                    "rounding_usdt",
                    "state_feedback_usdt",
                    "total_usdt",
                    "attribution_status",
                )
            }
        else:
            cfg = {f.name: kw.pop(f.name) for f in fields(V2ReplayConfig) if f.name in kw}
            results = {}
            for a in arms:
                config = V2ReplayConfig(
                    **cfg,
                    account_id=f"{run_id}:{a}:{capital:g}",
                    account_mode="ECONOMIC" if a == "E" else "EXECUTION",
                )
                results[a] = simulate_v2_replay(config, **kw)
    for a, res in results.items():
        res.summary["max_peak_dd_pct"] = sink.stats[a]["max_peak_dd_pct"]
    if output:
        for a, res in results.items():
            for k in TABLES:
                if k == "risk_5m" and sink.stats[a]["rows"]:
                    continue
                getattr(res, k).to_parquet(
                    Path(output) / f"{a}_{k}.parquet", index=False, row_group_size=8192
                )
    return results, bridge, sink.stats
