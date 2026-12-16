"""Matched-clock X4 evaluation, including repricing at retrospective shift destinations."""

import json
from types import SimpleNamespace

import numpy as np

from .s2_v15_cont_contracts import (
    AGES,
    COSTS,
    LEADERS,
    OUT,
    PURGE,
    RULES,
    SIDES,
    begin,
    destinations,
    eligible,
    load_inputs,
    paths,
    resources,
    tracks,
)
from .s2_v15_cont_exec import account, audit_episodes, decisions, schedule, signals
from .s2_v15_cont_labels import FEATURES
from .s2_v15_cont_model import charges, fit_track
from .s2_v15_exec_contracts import OOS_FOLD_STARTS_MS, OOS_FOLD_YEARS
from .s2_v15_exit_eval import (
    ADAPTIVE_SPECS,
    EXIT_MANAGERS,
    _stream_manager_r_vector,
    block_stats,
    build_adaptive_outcomes,
    evaluate_19shift_null,
    leave_best_week_out_lead,
)
from .s2_v15_exit_streams import _select_best_x0_horizon_on_mask
from .s2_v15_risk_reval_contracts import (
    RISK_REVAL_EVIDENCE_DIR,
    V15_RISK_25_LEV_5,
    check_host_memory,
    summarize_l3_risk_diagnostics,
    write_json_strict,
)

CASH = "PEER:CASH"
MOM = "PEER:MOMENTUM_24H_12H"
REFERENCE = RISK_REVAL_EVIDENCE_DIR / "exit_reval.json"
ANCHORS = (CASH, MOM, "X0@12H", "X0@24H", "X0_TRAIN_SEL", "X3")


def build_controls(asset):
    """Price X1–X3 once. The published summaries lack per-clock paired returns."""
    start = begin()
    tape, grid, _, streams, _ = load_inputs(asset)
    pairs = destinations(grid, streams)
    results, audit = build_adaptive_outcomes(tape, grid, pairs, config=V15_RISK_25_LEV_5)
    net = {m: np.full((2, grid.n_clocks, 2), np.nan) for m in ADAPTIVE_SPECS}
    for m, by_cost in results.items():
        for c, name in enumerate(COSTS):
            for (r, s), ep in by_cost[name].items():
                if ep.unsupported_reason is None:
                    net[m][c, r, SIDES.index(s)] = float(ep.net_r)
    stats = resources(start)
    np.savez_compressed(
        OUT / f"controls_{asset}.npz",
        time=grid.time,
        **net,
        parity=json.dumps(audit),
        stats=json.dumps(stats),
    )
    print(asset, "controls", stats, flush=True)


def mean(v):
    return float(np.mean(v)) if len(v) else None


def l1(fit, actions, other, features, subset):
    valid = subset[..., None] & np.isfinite(fit["actual"]) & (actions >= 0)
    h = actions[valid] == 1
    y, raw, cal, const = (fit[k][valid] for k in ("actual", "raw", "cal", "constant"))
    x3_hold = (features[..., FEATURES.index("since_signal")] > 0) | (
        features[..., FEATURES.index("last_4h")] > 0
    )
    slope = (
        float(np.mean((raw - raw.mean()) * (y - y.mean())) / raw.var())
        if len(y) and raw.var() > 0
        else 0.0
    )
    return {
        "n": len(y),
        "mse_raw": mean((raw - y) ** 2),
        "mse_cal": mean((cal - y) ** 2),
        "mse_constant": mean((const - y) ** 2),
        "oos_raw_slope": slope,
        "oos_raw_intercept": mean(y - slope * raw),
        "hold_dv": mean(y[h]),
        "exit_dv": mean(y[~h]),
        "hold_n": int(h.sum()),
        "exit_rate": mean(~h),
        "x3_exit_rate": mean(~x3_hold[valid]),
        "x3_exit_by_age": {
            age: mean(~x3_hold[..., k][valid[..., k]]) for k, age in enumerate(AGES)
        },
        "x3_agreement": mean(x3_hold[valid] == h),
        "adverse_fit_disagreement": mean(actions[valid] != other[valid]),
        "exit_by_age": {
            age: mean(actions[..., k][valid[..., k]] == 0) for k, age in enumerate(AGES)
        },
    }


def predict(tape, grid, bundle, streams, shadow, pairs):
    mask = eligible(grid.time)
    rho = charges(tape, grid, bundle.streams["MOMENTUM_24H"], paths(grid.asset)[0])
    schedules, models, parity, diagnostics = {}, {}, {}, {}
    export = {"origin_ms": grid.time[mask], "sides": SIDES, "ages_h": AGES}
    for track in tracks(grid.asset):
        fit, log = fit_track(grid.asset, track, grid, streams, shadow, rho)
        models[track] = log
        base, adverse = (decisions(fit[c]) for c in COSTS)
        for rule in RULES:
            key = f"{track}__{rule}"
            actions = base[rule]
            ages = schedule(actions)
            schedules[key] = ages
            export[key + "_action"] = actions[mask]
            export[key + "_exit_h"] = ages[mask]
            diagnostics[key] = {}
            for sid, sides in streams.items():
                subset = (sides[:, None] == SIDES) & mask[:, None]
                diagnostics[key][sid] = {
                    cost: l1(fit[cost], actions, adverse[rule], shadow["features"], subset)
                    for cost in COSTS
                }
            if rule == RULES[0]:
                parity[key] = audit_episodes(tape, grid, pairs, actions, shadow["net"])
    np.savez_compressed(OUT / f"x4_oos_decisions_{grid.asset}_0h.npz", **export)
    return (
        schedules,
        {"rho_by_boundary": rho, "models": models, "episode_parity": parity},
        diagnostics,
    )


def outcomes(net, pairs):
    """Minimal read-only fields consumed by the shared paired and shift evaluators."""
    return {
        cost: {
            (r, s): SimpleNamespace(
                net_r=net[c, r, SIDES.index(s)],
                unsupported_reason=None
                if np.isfinite(net[c, r, SIDES.index(s)])
                else "unsupported",
            )
            for r, s in pairs
        }
        for c, cost in enumerate(COSTS)
    }


def l2(grid, streams, bundle, x0, controls, schedules, shadow, pairs, selection):
    mask = eligible(grid.time)
    rows = np.flatnonzero(mask)
    t = grid.time[mask]
    result = {sid: {} for sid in streams}
    managers = (CASH, MOM, *EXIT_MANAGERS, *schedules)
    vectors = {sid: {} for sid in streams}
    for m in managers:
        adaptive = {}
        if m in schedules:
            index = schedules[m] // 4 - 1
            net = np.take_along_axis(shadow["net"], index[None, :, :, None], axis=-1)[..., 0]
            adaptive[m] = outcomes(net, pairs)
        elif m in ADAPTIVE_SPECS:
            adaptive[m] = outcomes(controls[m], pairs)
        for sid, directions in streams.items():
            result[sid][m] = {}
            sides = (
                np.zeros_like(directions)
                if m == CASH
                else bundle.streams["MOMENTUM_24H"]
                if m == MOM
                else directions
            )
            for cost in COSTS:
                args = {
                    "x0_arrays": x0,
                    "adaptive_outcomes": adaptive,
                    "train_sel_by_year": selection[sid],
                }
                manager = "X0@12H" if m in (MOM, CASH) else m
                v = _stream_manager_r_vector(grid, sides, manager, cost, indices=rows, **args)
                ok = np.isfinite(v)
                active = ok & (sides[rows] != 0)
                metrics = {
                    "vs_cash": block_stats(t[ok], v[ok]),
                    "active_only": block_stats(t[active], v[active]),
                }
                if sid in LEADERS and m not in (CASH, MOM):
                    metrics["null"] = evaluate_19shift_null(
                        grid, sides, m, cost, oos_full_day_mask=mask, **args
                    )
                result[sid][m][cost] = metrics
                vectors[sid][m, cost] = v
    # Pair on common supported clocks, independently for each contrast.
    for sid, values in vectors.items():
        for (m, cost), v in values.items():
            for anchor in ANCHORS[2:]:
                diff = v - values[anchor, cost]
                valid = np.isfinite(diff)
                result[sid][m][cost]["vs_" + anchor] = block_stats(t[valid], diff[valid])
    return result


def l3(tape, grid, bundle, streams, schedules, selection):
    mask = eligible(grid.time)
    managers = (CASH, MOM, *EXIT_MANAGERS, *schedules)
    result, parity = {}, {}
    for c, path in enumerate(paths(grid.asset)):
        cost = COSTS[c]
        peers = {}
        for sid, sides in streams.items():
            check_host_memory()
            weekly = {}
            by_manager = result.setdefault(sid, {})
            for m in managers:
                name = f"{m}:{cost}" if m in (CASH, MOM) else f"{sid}:{m}:{cost}"
                if m in peers:
                    metrics, weekly[m] = peers[m]
                else:
                    sigs = (
                        signals(
                            grid,
                            bundle.streams["MOMENTUM_24H"] if m == MOM else sides,
                            mask,
                            "X0@12H" if m == MOM else m,
                            selection[sid],
                            schedules.get(m),
                        )
                        if m != CASH
                        else []
                    )
                    verify = sid == LEADERS[0] and m.endswith(RULES[0])
                    acc, audit = account(tape, sigs, path, name, verify=verify)
                    if audit:
                        parity[name] = audit
                    metrics = summarize_l3_risk_diagnostics(acc, path=path)
                    metrics["mark_gap_origins_ms"] = [
                        e.decision_ms for e in acc.mark_gap_exposed_trades
                    ]
                    metrics["unresolved_tail"] = acc.unresolved_tail_trades
                    if acc.unresolved_tail_trades:
                        raise ValueError(f"Unresolved L3 position {name}")
                    weekly[m] = acc.weekly_returns
                    if m in (CASH, MOM):
                        peers[m] = metrics, weekly[m]
                by_manager.setdefault(m, {})[cost] = dict(metrics)
            for m in managers:
                by_manager[m][cost]["lbwo"] = {
                    a: leave_best_week_out_lead(weekly[m], weekly[a]) for a in ANCHORS
                }
            print(grid.asset, cost, sid, "accounts complete", flush=True)
    return result, parity


def verdict(asset, results):
    """Predeclared leading streams only. Never promote a diagnostic after inspection."""
    primary = tracks(asset)[0] + "__" + RULES[0]
    failures = {}
    for sid in LEADERS:
        row = results[sid][primary]
        fail = []
        for cost in COSTS:
            two, three = row["L2"][cost], row["L3"][cost]
            if two["vs_cash"]["mean"] <= 0:
                fail.append(f"{cost} L2 cash")
            if two["null"]["paired_lift_r"] <= 0:
                fail.append(f"{cost} L2 null")
            for peer in ANCHORS:
                baseline = results[sid][peer]["L3"][cost]
                if three["net_return"] <= baseline["net_return"]:
                    fail.append(f"{cost} L3 {peer}")
            if cost == COSTS[1]:
                if (two["null"]["t_7d"] or 0) <= 1:
                    fail.append("adverse null <= 1 weekly SE")
                for peer in ANCHORS[2:]:
                    if two["vs_" + peer]["mean"] <= 0:
                        fail.append(f"adverse L2 {peer}")
                for peer in ANCHORS:
                    if three["lbwo"][peer]["lbwo_return_lead"] <= 0:
                        fail.append(f"adverse LBWO {peer}")
        failures[sid] = fail
    return {
        "primary": primary,
        "advance": [sid for sid, f in failures.items() if not f],
        "failures": failures,
    }


def evaluate(asset):
    start = begin()
    tape, grid, bundle, streams, x0 = load_inputs(asset)
    pairs = destinations(grid, streams)

    def load(stage):
        with np.load(OUT / f"{stage}_{asset}.npz", allow_pickle=False) as f:
            if not np.array_equal(f["time"], grid.time):
                raise ValueError("Clock alignment mismatch")
            return dict(f)

    controls, shadow = load("controls"), load("shadow")
    if not np.array_equal(x0["time"], grid.time):
        raise ValueError("Wrong X0 cache")
    selection = {s: bundle.train_selected_x0_horizon[s] for s in streams if s != "M2_CONT_REJ"}
    selection["M2_CONT_REJ"] = {
        y: _select_best_x0_horizon_on_mask(
            streams["M2_CONT_REJ"], x0["valid"] & (grid.time + PURGE <= b), x0["base_net_r"]
        )[0]
        for y, b in zip(OOS_FOLD_YEARS, OOS_FOLD_STARTS_MS, strict=True)
    }
    schedules, report, one = predict(tape, grid, bundle, streams, shadow, pairs)
    print(asset, "model and episode parity complete", flush=True)
    two = l2(grid, streams, bundle, x0, controls, schedules, shadow, pairs, selection)
    ref = json.loads(REFERENCE.read_text())["assets"][asset]
    published = {}
    for sid in streams:
        published[sid] = {}
        for m, data in ref["streams"][sid]["managers"].items():
            published[sid][m] = {}
            for cost in COSTS:
                original = data["L2_25_5x"][cost]["vs_cash"]
                if two[sid][m][cost]["vs_cash"] != original:
                    raise ValueError(f"Baseline L2 drift {asset} {sid} {m} {cost}")
                published[sid][m][cost] = {
                    "l2_mean": original["mean"],
                    "l3_return": data["L3_25_5x"][cost]["net_return"],
                }
    print(asset, "L2 matched published controls", flush=True)
    three, parity = l3(tape, grid, bundle, streams, schedules, selection)
    results = {
        s: {
            m: {"L1": one[m][s] if m in one else None, "L2": two[s][m], "L3": three[s][m]}
            for m in two[s]
        }
        for s in streams
    }
    report.update(
        asset=asset,
        streams=results,
        train_selected=selection,
        mark_gaps_ms=tape.mark_gap_windows(),
        l3_parity=parity,
        published_25_5x=published,
        control_parity=json.loads(str(controls["parity"])),
        resources={
            "shadow": json.loads(str(shadow["stats"])),
            "controls": json.loads(str(controls["stats"])),
            "evaluation": resources(start),
        },
    )
    write_json_strict(OUT / f"report_{asset}.json", report)
    print(asset, report["resources"], flush=True)
