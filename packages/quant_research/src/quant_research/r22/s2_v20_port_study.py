"""Frozen Sleeve A study, paired costs, gap sensitivity and parity receipts."""

from __future__ import annotations

from dataclasses import replace

import numpy as np

from .._common import ZERO, ResearchError, exact
from .s2_v15_exec_contracts import MS_DAY, OOS_START_MS
from .s2_v15_short72_contracts import (
    ASSETS,
    COSTS,
    EXPECTED_OOS_72H_CLOCKS,
    OOS_72H_FULL_DAY_END_EXCL_MS,
    PURGE_72H_MS,
    X3_PROT_72H_EXT,
    load_short72_asset_inputs,
    make_short72_paths,
)
from .s2_v15_short72_eval import _build_l3_signals
from .s2_v15_short72_exec import assert_short72_episode_parity, run_l3_account_short72
from .s2_v20_port_engine import INITIAL, prepare, simulate, slow_days
from .s2_v20_port_metrics import economics, score
from .s2_v20_port_risk import PRIMARY, TIERS

BASE, ADV = COSTS
VARIANTS = [*TIERS, *(t + "+SOL_SUB" for t in PRIMARY), *(t + "+P1" for t in PRIMARY)]


def load_inputs():
    tapes, baseline, excluded, audit = {}, {}, set(), {}
    for a in ASSETS:
        data = load_short72_asset_inputs(a)
        spec = "X3_PROT@72H" if a == "BTCUSDT" else "X3@24H"
        tapes[a] = data.tape
        baseline[a] = _build_l3_signals(data, data.entry_streams["M1_COMP_BO_Q40"], spec)
        if a == "SOLUSDT":
            excluded = set(data.grid.time[data.mark_gap_72h_flag & data.oos_mask].tolist())
        audit[a] = {
            "tape": data.tape_source,
            "mech": data.mech_source,
            "q40": data.q40_audit,
            "clocks": len(data.oos_rows),
            "signals": len(baseline[a]),
            "exit": spec,
            "gaps": data.tape.mark_gap_windows(),
            "x0_sha256": data.x0_cache_sha256,
            "x3_sha256": data.x3_24h_cache_sha256,
        }
        del data
    slow = slow_days(tapes, range(OOS_START_MS, OOS_72H_FULL_DAY_END_EXCL_MS, MS_DAY))
    return tapes, baseline, excluded, slow, audit


def _key(ep):
    return (
        ep.asset,
        ep.decision_ms,
        ep.side,
        ep.exit_label,
        ep.filled,
        ep.first_fill_ms,
        ep.exit_reason,
        ep.resolution_ms,
        ep.free_decision_ms,
    )


def isolation(a, tape, sigs):
    receipt = {}
    for i, path in enumerate(make_short72_paths(a)):
        ref = run_l3_account_short72(tape, sigs, path, policy_name="ISO", start_ms=OOS_START_MS)
        run = simulate({a: tape}, {a: sigs}, TIERS["PORT_AGG_75"], adverse=bool(i))
        expected = {_key(ep) for ep in ref.trades if ep.filled}
        actual = {_key(tr.episode) for tr in run.trades if tr.episode.filled}
        flips = len(expected ^ actual)
        error = abs(float(run.final_nav) / ref.metrics["final_nav"] - 1)
        if flips or error >= 1e-6 or ref.unresolved_tail_trades:
            raise ResearchError(
                f"{a} isolation mismatch: {flips=} {error=} {list(expected ^ actual)[:2]}"
            )
        receipt[path.cost.name] = {
            "filled": len(actual),
            "decision_flips": flips,
            "relative_nav_error": error,
            "final_nav": float(run.final_nav),
            "reference_nav": ref.metrics["final_nav"],
        }
    return receipt


def sample_native(variant, run, tapes):
    """Stratify by committed slots at decision, including exits due at the next open."""
    categories = {
        "PORT_AGG_75": ("simultaneous", "protection"),
        "PORT_NET_50": ("hedged_third",),
        "PORT_NET_50+SOL_SUB": ("hedged_overlap",),
        "PORT_MOD_175+P1": ("half",),
    }.get(variant, ())
    if not categories:
        return []
    rows = {(d["ms"], d["asset"]): d for d in run.decisions}
    strata = {k: [] for k in categories}
    fills = [tr for tr in run.trades if tr.episode.filled]
    for tr in fills:
        ep = tr.episode
        d = rows[ep.decision_ms, ep.asset]
        active = [
            other.episode.side
            for other in fills
            if other.episode.decision_ms <= ep.decision_ms < other.episode.free_decision_ms
        ]
        if len(active) < 2:
            continue
        overlap = sum(
            x.episode.first_fill_ms <= ep.first_fill_ms < x.episode.resolution_ms for x in fills
        )
        tags = {
            "hedged_overlap": overlap == 3 and d["hedged_third"],
            "simultaneous": d["simultaneous"] > 1,
            "protection": ep.exit_label == "X3_PROT@72H" and ep.exit_reason.startswith("X3P_"),
            "half": d["half"],
            "hedged_third": len(active) == 3 and len(set(active)) == 2 and d["hedged_third"],
        }
        for key in categories:
            if tags[key]:
                strata[key].append(tr)
    receipts = []
    for key, group in strata.items():
        if not group:
            raise ResearchError(f"Empty native parity stratum {key} for {variant}")
        for idx in np.linspace(0, len(group) - 1, min(len(group), 12), dtype=int):
            tr = group[idx]
            ep = tr.episode
            direct = tr.ticket.price(tapes[ep.asset], ep.planned_qty, direct=True)
            assert_short72_episode_parity(ep, direct, ctx=f"{variant} {key} {ep.decision_ms}")
            if ep.cash_qty_checkpoints != direct.cash_qty_checkpoints or _key(ep) != _key(direct):
                raise ResearchError("Posting or decision discrepancy")
            receipts.append(
                {
                    "group": key,
                    "asset": ep.asset,
                    "ms": ep.decision_ms,
                    "exit": ep.exit_reason,
                    "policy": ep.exit_label,
                    "cost": ep.cost_name,
                    "nav": str(tr.ticket.nav),
                    "qty": str(ep.planned_qty),
                    "net": str(ep.net_usdt),
                    "resolution_ms": ep.resolution_ms,
                    "decision_flips": 0,
                    "slots_after_fill": sum(
                        x.episode.first_fill_ms <= ep.first_fill_ms < x.episode.resolution_ms
                        for x in fills
                    ),
                }
            )
    return receipts


@exact
def fixed_l2(tapes, signals, spec, slow):
    """Independent opportunities, no inventory displacement. Pair the exact BASE ticket."""
    pairs = {c: [] for c in COSTS}
    committed = {a: ZERO for a in signals}
    for a, sigs in signals.items():
        paths = make_short72_paths(a)
        for sig in sigs:
            t = sig.decision_ms
            half = sig.side == 1 and t - t % MS_DAY in slow
            target = spec.per_trade_risk / (2 if half else 1)
            ticket, _ = prepare(tapes[a], sig, paths[0], INITIAL, target)
            if ticket is None:
                continue
            f = paths[0].filters.resolve(t)
            qty = (
                min(target, spec.max_gross_leverage / ticket.request.leverage_per_risk)
                // ticket.request.step
            ) * f.lot_step
            if not qty:
                continue
            for path in paths:
                ep = replace(ticket, path=path).price(tapes[a], qty)
                if ep.unresolved_tail or ep.resolution_ms - t > PURGE_72H_MS:
                    raise ResearchError("Unresolved L2")
                pairs[path.cost.name].append(ep)
            if _key(pairs[BASE][-1]) != _key(pairs[ADV][-1]):
                raise ResearchError("L2 pair diverged")
            committed[a] += ticket.unit * pairs[BASE][-1].filled_qty
    out = {}
    for cost, eps in pairs.items():
        stats = economics(eps, sum(committed.values()))
        stats.update(
            opportunities=sum(map(len, signals.values())),
            reference_risk_usdt=float(INITIAL * spec.per_trade_risk),
            net_r_per_clock=stats["net_usdt"]
            / float(INITIAL * spec.per_trade_risk)
            / EXPECTED_OOS_72H_CLOCKS,
            by_asset={
                a: economics([e for e in eps if e.asset == a], committed[a]) for a in signals
            },
        )
        out[cost] = stats
    return out


def paired(tapes, signals, spec, slow):
    base = simulate(tapes, signals, spec, slow=slow)
    free = simulate(tapes, signals, spec, slow=slow, adverse=True)
    # This shadow changes only the cash path, keeping BASE stop sizing quotes.
    shadow = simulate(tapes, signals, spec, slow=slow, adverse=True, base_sizing=True)
    nav_changes = [
        {"ms": x["ms"], "asset": x["asset"], "base": x["reasons"], "shadow": y["reasons"]}
        for x, y in zip(base.decisions, shadow.decisions, strict=True)
        if (x["status"], x["reasons"]) != (y["status"], y["reasons"])
    ]
    pins = base.actions()
    changes = [
        {"ms": t, "asset": a, "base": pins[t, a], "unpinned": v}
        for (t, a), v in free.actions().items()
        if pins[t, a] != v
    ]
    drift = [
        {"ms": x["ms"], "asset": x["asset"], "base": x["reasons"], "adverse": y["reasons"]}
        for x, y in zip(base.decisions, free.decisions, strict=True)
        if x["reasons"] != y["reasons"]
    ]
    adv = simulate(tapes, signals, spec, slow=slow, adverse=True, pinned=base)
    if any(x["status"] != y["status"] for x, y in zip(base.decisions, adv.decisions, strict=True)):
        raise ResearchError("Paired clipping status flip")
    if adv.actions() != pins or [_key(t.episode) for t in base.trades if t.episode.filled] != [
        _key(t.episode) for t in adv.trades if t.episode.filled
    ]:
        raise ResearchError("Paired entry/exit decision flip")
    return {BASE: base, ADV: adv}, {
        "pinned_decision_flips": 0,
        "unpinned_action_changes": changes,
        "unpinned_reason_changes": drift,
        "nav_only_boundary_changes": nav_changes,
        "pinned_size_differences_vs_free": sum(
            x.get("qty") != y.get("qty") for x, y in zip(adv.decisions, free.decisions, strict=True)
        ),
        "unpinned_final_nav": float(free.final_nav),
    }


def variant_inputs(variant, inputs):
    _, baseline, _, slow, _ = inputs
    parent, _, adjustment = variant.partition("+")
    spec = TIERS[parent]
    signals = dict(baseline)
    if adjustment == "SOL_SUB":
        signals["SOLUSDT"] = [replace(s, exit_spec=X3_PROT_72H_EXT) for s in baseline["SOLUSDT"]]
    if adjustment != "P1":
        slow = frozenset()
    return signals, spec, slow


def study(variant, inputs):
    tapes, _, excluded, _, _ = inputs
    signals, spec, slow = variant_inputs(variant, inputs)
    runs, pair = paired(tapes, signals, spec, slow)
    kept = [s for s in signals["SOLUSDT"] if s.decision_ms not in excluded]
    dropped = len(signals["SOLUSDT"]) - len(kept)
    clean = paired(tapes, dict(signals, SOLUSDT=kept), spec, slow)[0] if dropped else runs
    metrics, curves, logs, checks = {}, {}, [], []
    for cost, run in runs.items():
        stats, curves[cost] = score(run, tapes, spec)
        checks.extend(sample_native(variant, run, tapes))
        logs.extend(dict(variant=variant, cost=cost, **d) for d in run.decisions)
        safe = score(clean[cost], tapes, spec)[0] if dropped else stats
        if safe["exposed_trades"]:
            raise ResearchError("Residual SOL mark gap")
        stats["gap_free"] = {
            "suppressed": dropped,
            "net_return": safe["net_return"],
            "max_dd": safe["max_dd"],
            "trades": safe["trades"],
            "exposed_trades": safe["exposed_trades"],
            "delta_return": safe["net_return"] - stats["net_return"],
        }
        metrics[cost] = stats
    return {"l3": metrics, "pair": pair, "native": checks}, curves, logs
