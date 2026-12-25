"""Shared research pipeline. Only decision features are passed to weight functions."""

import itertools
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

from ..lanes.common import (
    TargetOrderIntent,
    prepare_market_tape,
    run_attribution_bridge_replay,
    run_dual_account_replay,
)
from .composable import (
    ComposableStrategySpec,
    SystemStrategy,
    entry_weights,
    exit_target,
    horizon_ms,
    weights,
)
from .hygiene import (
    append_registry,
    daily_returns,
    digest,
    moving_block_bootstrap,
    validate_registry,
)
from .panel_store import CLOCK_MS, DEV, load_panel, load_v2_inputs
from .preflight import replay_probe, run_preflight_checks
from .quick_eval import DEFAULT_CAPITALS, DEFAULT_COSTS, DEFAULT_FUNDING, evaluate_weights, vector


def adapt_to_v2_policy(strategy, panel, targets=None):
    if isinstance(strategy, SystemStrategy):
        # Each account receives its own copy of callable objects and rolling model state.
        policies = {}

        def policy(state):
            if state.account_id not in policies:
                policies[state.account_id] = deepcopy(strategy)
            return policies[state.account_id]

        def decide(view, state, model):
            spec = policy(state)
            if spec.refit is not None:
                model = spec.refit(view, state)
                if model is None:
                    return ()
                ok, reasons = model.validate_at_decision(view.decision_ms)
                if not ok:
                    raise ValueError(f"invalid refit timing {reasons}")
            return spec.decide(view, state, model)

        def safety(view, state):
            return policy(state).safety_decide(view, state)

        return decide, safety if strategy.safety_decide else None
    composed = isinstance(strategy, ComposableStrategySpec)
    if composed:
        targets = entry_weights(strategy, panel.decision)
        cap = horizon_ms(strategy)
        spells = {}
        exits = {}
        trends = (
            {
                sym: pd.Series(data["close"]).rolling(strategy.lookback).mean().to_numpy()
                for sym, data in panel.decision.items()
            }
            if strategy.exit == "trend_invalidation"
            else {}
        )
    elif targets is None:
        targets = weights(strategy, panel.decision)
    step = CLOCK_MS[panel.clock]

    def terminal(view):
        return view.decision_ms + step + 600000 > view.authorized_end_ms

    def orders(view, state, closing):
        if closing != terminal(view):
            return []
        t = view.decision_ms
        i = (t - int(panel.decision_ms[0])) // step
        if not 0 <= i < len(panel.decision_ms) or panel.decision_ms[i] != t:
            raise ValueError("clock mismatch")
        result = []
        for sym, a in targets.items():
            price = view.reference_prices.get(sym)
            if price is None:
                continue
            pos = state.positions.get(sym)
            pending = any(it.symbol == sym for it in state.pending_targets)
            units = 0.0 if closing else float(a[i]) * state.initial_capital_usdt / price
            reason = "terminal" if closing else "target"
            if composed and not closing:
                key = (state.account_id, sym)
                if pos is None:
                    spells.pop(key, None)
                    if pending or not units:
                        continue
                    reason = "entry"
                else:
                    # Only confirmed fills advance the spell, including trim confirmation.
                    qty = pos.signed_units
                    spell = (t - pos.exposure_age_ms, np.sign(qty), pos.avg_entry_price)
                    previous, best, trim_from = spells.get(key, (None, 0.0, None))
                    if previous != spell:
                        best, trim_from = 0.0, None
                    trimmed = trim_from is not None and abs(qty) < trim_from
                    if state.account_id not in exits:
                        exits[state.account_id] = deepcopy(strategy)
                    data = panel.decision[sym]
                    if callable(strategy.exit):
                        data = {k: v[: i + 1] for k, v in data.items()}
                    trend = np.nan
                    if trends:
                        trend = trends[sym][i]
                        # Anchor the rolling window at the actual fill while its
                        # last pre-fill observation is still inside the window.
                        j = panel.decision_ms.searchsorted(spell[0], side="left") - 1
                        if max(0, i - strategy.lookback + 1) <= j:
                            trend += (pos.avg_entry_price - data["close"][j]) / strategy.lookback
                    units, best, wants_trim = exit_target(
                        exits[state.account_id],
                        data,
                        i,
                        qty,
                        pos.avg_entry_price,
                        pos.exposure_age_ms,
                        price,
                        trend,
                        a[i],
                        cap,
                        best,
                        trimmed,
                    )
                    if wants_trim and not trimmed:
                        trim_from = abs(qty)
                    spells[key] = (spell, best, trim_from)
                    if units == qty or pending:
                        continue
                    reason = "exit" if not units else "trim"
            if not units and pos is None and not pending:
                continue
            value = units * price
            result.append(
                TargetOrderIntent(
                    f"{sym}-{t}",
                    str(t),
                    sym,
                    units,
                    t,
                    t,
                    reason,
                    role="terminal" if closing else "alpha",
                    reference_price=price,
                    initial_risk_usdt=max(0.01, abs(value) * 0.01),
                )
            )
        return result

    return lambda v, s, m: orders(v, s, False), lambda v, s: orders(v, s, True)


def _registry(path, strategy, panel, report, registry_status=None, failure_class=None):
    accounts = report.get("l3", report).get("accounts", {})
    invalid = any(
        arm["violations"] or arm["verdict"] != "PASS"
        for account in accounts.values()
        for arm in account.values()
        if isinstance(arm, dict) and "verdict" in arm
    )
    status = (
        registry_status
        if registry_status is not None
        else ("INVALID" if invalid else "INCONCLUSIVE")
    )
    if failure_class is None:
        failure_class = "engineering_invalid" if status == "INVALID" else "none"
    append_registry(
        path,
        {
            "id": digest(report),
            "family_and_mechanism": strategy.name,
            "variant_and_components": repr(strategy),
            "status": status,
            "failure_class": failure_class,
            "evidence_summary": json.dumps(report, allow_nan=False),
            "provenance": panel.fingerprint,
            "revival_or_lineage": "workbench",
        },
    )


def _tape(inputs):
    return prepare_market_tape(
        **{k: inputs[k] for k in ("raw_5m_perp_by_symbol", "raw_5m_mark_by_symbol")}
    )


def _windows(daily):
    gaps = (
        np.flatnonzero(
            np.diff(daily.index.to_numpy(dtype="datetime64[D]")) > np.timedelta64(1, "D")
        )
        + 1
    )
    return np.split(daily.to_numpy(), gaps)


def _stats(arm, trace_dir, label):
    daily = daily_returns(arm.hourly_mtm)
    out = {
        "verdict": arm.verdict,
        "certified": arm.certification_valid,
        "terminal": arm.terminal_status,
        "net_usdt": arm.summary["net_pnl_usdt"],
        "fills": len(arm.fills),
        "days": len(daily),
        "violations": len(arm.violations),
    }
    if len(daily):
        windows = _windows(daily)
        out["daily_sharpe"] = (
            float(np.sqrt(365) * daily.mean() / daily.std()) if daily.std() > 0 else None
        )
        out["mbb_mean_p05"] = float(np.quantile(moving_block_bootstrap(windows), 0.05))
    if trace_dir:
        folder = Path(trace_dir) / label
        folder.mkdir(parents=True, exist_ok=True)
        for field in (
            "intents",
            "fills",
            "violations",
            "hourly_mtm",
            "funding_events",
            "rejections",
        ):
            getattr(arm, field).to_parquet(folder / f"{field}.parquet", index=False)
        out["trace"] = str(folder)
    return out


def run_e2e(
    strategy,
    stage="l2",
    *,
    panel=None,
    symbols=("BTCUSDT",),
    window=None,
    capitals=DEFAULT_CAPITALS,
    cost_bps=DEFAULT_COSTS,
    adverse_funding_mults=DEFAULT_FUNDING,
    comparator=None,
    registry_path=None,
    registry_status=None,
    failure_class=None,
    trace_dir=None,
    inputs=None,
    prepared_tape=None,
    cache_dir=None,
    sparse_schedule=None,
):
    validate_registry(
        "INCONCLUSIVE" if registry_status is None else registry_status,
        "none" if failure_class is None else failure_class,
    )
    if stage not in ("l2", "preflight", "l3_fast", "l3_full"):
        raise ValueError("bad stage")
    window = window or (panel.window if panel else DEV)
    panel = panel or load_panel(symbols, strategy.decision_clock, window, cache_dir=cache_dir)
    if panel.clock != strategy.decision_clock or tuple(panel.window) != tuple(window):
        raise ValueError("panel scope mismatch")
    if trace_dir:
        trace_dir = (
            Path(trace_dir)
            / digest(
                [
                    repr(strategy),
                    panel.fingerprint,
                    stage,
                    vector(cost_bps).tolist(),
                    vector(adverse_funding_mults).tolist(),
                ]
            )[:20]
        )
    if comparator and comparator.decision_clock != panel.clock:
        raise ValueError("comparator clock mismatch")
    costs, mults = vector(cost_bps), vector(adverse_funding_mults)
    caps = vector(capitals)
    if (caps <= 0).any():
        raise ValueError("positive capitals required")
    system = isinstance(strategy, SystemStrategy)
    report = {
        "stage": stage,
        "name": strategy.name,
        "panel": panel.fingerprint,
        "window": window,
        "cost_bps": costs.tolist(),
        "funding_mults": mults.tolist(),
    }
    targets = None
    if stage != "l2" and comparator and not isinstance(comparator, SystemStrategy):
        run_preflight_checks(comparator, panel, sparse_schedule=sparse_schedule)
    if not system or strategy.weights_fn is not None:
        targets = weights(strategy, panel.decision)

        def evaluate(a, ref=None):
            return evaluate_weights(
                panel, a, caps, cost_bps=costs, adverse_funding_mults=mults, comparator=ref
            )

        delta = evaluate(weights(comparator, panel.decision))["net_return"] if comparator else None
        report["l2"] = evaluate(targets, delta)
        if stage != "l2":
            report["preflight"] = run_preflight_checks(
                strategy, panel, sparse_schedule=sparse_schedule
            )
    elif stage == "l2":
        raise ValueError("SystemStrategy requires weights_fn for screening")
    if stage.startswith("l3") or (stage != "l2" and (system or sparse_schedule is not None)):
        if inputs is None:
            inputs = load_v2_inputs(tuple(panel.decision), window)
        if set(inputs["raw_5m_perp_by_symbol"]) != set(panel.decision):
            raise ValueError("source universe mismatch")
        for name, column in (
            ("raw_5m_perp_by_symbol", "open_ms"),
            ("raw_5m_mark_by_symbol", "open_ms"),
        ):
            for df in inputs[name].values():
                if not df.empty and (
                    (df[column] >= DEV[1]).any()
                    or ("available_ms" in df and (df.available_ms >= 1777593600000).any())
                ):
                    raise ValueError("unsafe replay frame")
        tape = prepared_tape or _tape(inputs)
        if system or sparse_schedule is not None:
            report["replay_probe"] = replay_probe(
                strategy, panel, inputs, tape, caps[0], sparse_schedule
            )
            if stage == "preflight":
                if registry_path:
                    _registry(
                        registry_path, strategy, panel, report, registry_status, failure_class
                    )
                return report
        common = dict(
            inputs,
            prepared_tape=tape,
            authorized_start_ms=window[0],
            authorized_end_ms=window[1],
            decision_clock_ms=CLOCK_MS[panel.clock],
            decision_timestamps_ms=panel.decision_ms
            if sparse_schedule is None
            else sparse_schedule,
            data_digest=panel.fingerprint,
        )

        def replay(spec, cap, bp, mult, bridge=False):
            decide, safety = adapt_to_v2_policy(spec, panel, targets if spec is strategy else None)
            fn = run_attribution_bridge_replay if bridge else run_dual_account_replay
            return fn(
                **common,
                run_id=spec.name,
                initial_capital_usdt=float(cap),
                decide=decide,
                safety_decide=safety,
                model_ref=getattr(spec, "model_ref", None),
                cost_bp_per_side=float(bp),
                adverse_funding_mult=float(mult),
            )

        report["accounts"] = {}
        for cap in caps:
            label = f"{cap:g}"
            if stage == "l3_full":
                bridge = replay(strategy, cap, costs[0], mults[0], True)
                account = {
                    k: _stats(getattr(bridge, "arm_" + k), trace_dir, label + k) for k in "EGOX"
                }
                account["bridge_usdt"] = [
                    bridge.omission_usdt,
                    bridge.rounding_usdt,
                    bridge.state_feedback_usdt,
                    bridge.total_usdt,
                ]
                daily_x = daily_returns(bridge.arm_X.hourly_mtm)
                del bridge
                for bp, m in [
                    *((b, mults[0]) for b in costs[1:]),
                    *((costs[0], m) for m in mults[1:]),
                ]:
                    key = f"{bp:g}bp-{m:g}x"
                    account[key] = _stats(
                        replay(strategy, cap, bp, m).execution, trace_dir, label + key
                    )
                if comparator:
                    ref = replay(comparator, cap, costs[0], mults[0]).execution
                    account["comparator"] = _stats(ref, trace_dir, label + "-comparator")
                    paired = pd.concat([daily_x, daily_returns(ref.hourly_mtm)], axis=1).dropna()
                    if len(paired):
                        means = moving_block_bootstrap(_windows(paired))
                        account["delta_mean_p05"] = float(
                            np.quantile(means[:, 0] - means[:, 1], 0.05)
                        )
                    account["delta_usdt"] = account["X"]["net_usdt"] - ref.summary["net_pnl_usdt"]
            else:
                dual = replay(strategy, cap, costs[0], mults[0])
                account = {
                    "E": _stats(dual.economic, trace_dir, label + "E"),
                    "X": _stats(dual.execution, trace_dir, label + "X"),
                }
            report["accounts"][label] = account
    if registry_path:
        _registry(registry_path, strategy, panel, report, registry_status, failure_class)
    return report


def run_variant_sweep(
    base,
    variants,
    *,
    panel=None,
    panels=None,
    symbols=("BTCUSDT",),
    window=None,
    capitals=DEFAULT_CAPITALS,
    cost_bps=DEFAULT_COSTS,
    adverse_funding_mults=DEFAULT_FUNDING,
    registry_path=None,
    registry_status=None,
    failure_class=None,
    promote=(),
    inputs=None,
    workers=2,
    **kwargs,
):
    validate_registry(
        "INCONCLUSIVE" if registry_status is None else registry_status,
        "none" if failure_class is None else failure_class,
    )
    if isinstance(variants, dict):
        variants = [
            dict(zip(variants, v, strict=True)) for v in itertools.product(*variants.values())
        ]
    specs = [base] + [replace(base, **v) for v in variants]
    shared = dict(panels or {})
    if panel is not None:
        shared[panel.clock] = panel
    if shared:
        first = next(iter(shared.values()))
        symbols, window = tuple(first.decision), window or first.window
    window = window or DEV
    for spec in specs:
        if spec.decision_clock not in shared:
            shared[spec.decision_clock] = load_panel(
                symbols, spec.decision_clock, window, cache_dir=kwargs.get("cache_dir")
            )
    opts = {
        "capitals": capitals,
        "cost_bps": cost_bps,
        "adverse_funding_mults": adverse_funding_mults,
        "window": window,
    }

    def screen(spec):
        return run_e2e(spec, panel=shared[spec.decision_clock], **opts)["l2"]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        ref, *results = pool.map(screen, specs)
    if promote:
        inputs = inputs or load_v2_inputs(symbols, window)
        tape = _tape(inputs)
    rows = []
    for i, (spec, result) in enumerate(zip(specs[1:], results, strict=True)):
        row = {
            "index": i,
            "variant": repr(spec),
            "net_return": result["net_return"],
            "delta": result["net_return"] - ref["net_return"],
            "max_drawdown": result["max_drawdown"],
            "capitals": result["capitals"],
        }
        if i in promote:
            options = kwargs.copy()
            if options.get("trace_dir"):
                options["trace_dir"] = Path(options["trace_dir"]) / str(i)
            row["l3"] = run_e2e(
                spec,
                "l3_full",
                panel=shared[spec.decision_clock],
                inputs=inputs,
                prepared_tape=tape,
                **opts,
                **options,
            )
        if registry_path:
            _registry(
                registry_path,
                spec,
                shared[spec.decision_clock],
                row,
                registry_status,
                failure_class,
            )
        rows.append(row)
    return rows
