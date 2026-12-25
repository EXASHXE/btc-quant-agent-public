"""Replay frozen checkpoint instructions with the unmodified native reduce-only manager.

X4 has no discretionary action before its first EXIT. Its stopping time is
therefore an exact native X0 cap: the manager submits the uncovered residual
with stop=None only at that close. Protective orders keep priority throughout.
No outcome, account NAV or cost scenario enters the stopping-time calculation.
"""

import numpy as np

from .._common import exact
from . import lifecycle as life
from .s2_v15_cont_contracts import AGES, HORIZONS, RULES, SIDES, paths
from .s2_v15_cont_labels import ticket
from .s2_v15_exec_contracts import MS_4H, OOS_START_MS, X0_24H, ExitPolicySpec
from .s2_v15_exec_kernel import (
    L3Signal,
    _EpisodeManager,
    _step_bar_account,
    price_x0_shared_48h,
    run_episode_lifecycle,
    run_l3_account,
)
from .s2_v15_exec_tape import to_dec
from .s2_v15_exec_x0_cache import _assert_episode_parity
from .s2_v15_exit_eval import ADAPTIVE_SPECS
from .s2_v15_exit_streams import exit_spec_for_train_selected_x0


def decisions(fit):
    """-1 absent, 0 EXIT (including ties), 1 HOLD. Preserve shadow rows for L1."""
    scores = (fit["cal"] - fit["se"], fit["cal"], fit["raw"])
    return {
        name: np.where(np.isfinite(score), score > 0, -1).astype(np.int8)
        for name, score in zip(RULES, scores, strict=True)
    }


def exit_age(actions):
    """Any earlier hard stop always overrides this discretionary schedule."""
    for age, action in zip(AGES, actions, strict=True):
        if action == 0:
            return age
    return 24


def schedule(actions):
    return np.where(actions == 0, AGES, 24).min(axis=-1).astype(np.int8)


def episode(tape, grid, r, side, path, actions, *, direct=False):
    h = exit_age(actions)
    fixed = ticket(tape, grid, r, side, paths(tape.asset)[0])
    kwargs = {
        "bar_idx": int(grid.bar_idx[r]),
        "side": side,
        "atr_4h": grid.atr_4h_dec[r],
        "path": path,
        "ticket_override": fixed,
    }
    if direct:
        return run_episode_lifecycle(tape, exit_spec=ExitPolicySpec("X0", h), **kwargs)
    return price_x0_shared_48h(tape, horizons=HORIZONS, **kwargs)[h]


@exact
def replay_checkpoints(tape, grid, r, side, path, actions):
    """Independent streaming witness, consuming one instruction only at its completed bar."""
    origin, i = int(grid.time[r]), int(grid.bar_idx[r])
    fixed = ticket(tape, grid, r, side, paths(tape.asset)[0])
    if fixed is None:
        return run_episode_lifecycle(
            tape, bar_idx=i, side=side, atr_4h=grid.atr_4h_dec[r], path=path, exit_spec=X0_24H
        )
    stop, qty = fixed
    cfg = path.config
    acc = life._Account(cfg.initial_cash, path.terms, path.execution)
    mgr = _EpisodeManager(
        asset=tape.asset,
        origin_ms=origin,
        side=side,
        exit_spec=X0_24H,
        ep_id=f"X4:{origin}:{side}",
        cash0=cfg.initial_cash,
        budget=cfg.initial_cash * cfg.risk_fraction,
        entry_atr=grid.atr_4h_dec[r],
        signal_close=grid.prior_close_dec[r],
        planned_stop=stop,
        planned_qty=qty,
    )
    now = origin
    k = i - 1

    def policy(row, state):
        elapsed = row.available_ms - origin
        step, rem = divmod(elapsed, MS_4H)
        trigger = (
            not mgr.flattening
            and state.quantity
            and not rem
            and 1 <= step <= 5
            and actions[step - 1] == 0
        )
        if trigger:
            mgr.cap_ms = row.available_ms
        orders = mgr.decide(row.available_ms, to_dec(tape.close[k]), state, path)
        if trigger:
            flat = [o for o in orders if isinstance(o, life.Intent)]
            if len(flat) != 1 or flat[0].stop is not None or flat[0].delta != -state.quantity:
                raise ValueError("Invalid checkpoint flatten")
        return orders

    def book(step):
        nonlocal now
        mgr.book_step(step, None, None)
        now = step.record.time_ms
        return step.state.insolvent or (not step.state.quantity and not step.state.orders)

    first = life.Record(
        tape.asset,
        f"dec@{i}",
        origin,
        origin,
        life.Observation(
            mark=tape.mark_price(i - 1, "close", allow_perp_proxy=False), allow_discretionary=False
        ),
        tape.source_tag,
        quality=tape.quality,
    )
    book(acc.advance(first, policy, cfg.priority))
    gap = False
    lo, hi = np.searchsorted(tape.ft, [origin, origin + 7 * MS_4H], side="right")
    for k in range(i, min(i + 7 * 48 + 1, tape.n_bars)):
        done, _, missing = _step_bar_account(
            acc,
            tape,
            k,
            path=path,
            f_lo=lo,
            f_hi=hi,
            is_last=False,
            policy_fn=policy,
            on_step_fn=book,
        )
        gap |= missing
        if done:
            return mgr.build_result(
                path=path,
                final_cash=acc.cash,
                resolution_ms=now,
                unresolved_tail=False,
                mark_gap_exposed=gap,
            )
    raise ValueError("Unresolved checkpoint witness")


def audit_episodes(tape, grid, pairs, actions, net):
    checks = {}
    ordered = sorted(pairs)
    sample = ordered[:: max(1, len(ordered) // 24)]
    for c, path in enumerate(paths(tape.asset)):
        counts = {}
        for r, side in sample:
            j = SIDES.index(side)
            seq = actions[r, j]
            h = exit_age(seq)
            args = (tape, grid, r, side, path, seq)
            fast, native = episode(*args), episode(*args, direct=True)
            _assert_episode_parity(fast, native, ctx=f"X4 {tape.asset} {r} {side}")
            _assert_episode_parity(
                replay_checkpoints(*args), native, ctx=f"X4 streaming {tape.asset} {r} {side}"
            )
            cached = net[c, r, j, HORIZONS.index(h)]
            if (not np.isfinite(cached)) != (native.unsupported_reason is not None) or (
                np.isfinite(cached) and cached != float(native.net_r)
            ):
                raise ValueError("Shadow cache disagrees with lifecycle")
            key = "stop" if native.stopped else str(h)
            counts[key] = counts.get(key, 0) + 1
        checks[path.cost.name] = {"n": len(sample), "mismatches": 0, "by_exit": counts}
    return checks


def signals(grid, sides, mask, manager, selection, ages=None):
    sigs = []
    for r in np.flatnonzero(mask & (sides != 0)):
        t, s = int(grid.time[r]), int(sides[r])
        if ages is not None:
            spec = ExitPolicySpec("X0", int(ages[r, SIDES.index(s)]))
        elif manager in ADAPTIVE_SPECS:
            spec = ADAPTIVE_SPECS[manager]
        elif manager == "X0_TRAIN_SEL":
            spec = exit_spec_for_train_selected_x0(selection, t)
        else:
            spec = ExitPolicySpec("X0", {"X0@12H": 12, "X0@24H": 24}[manager])
        sigs.append(
            L3Signal(
                t,
                int(grid.bar_idx[r]),
                s,
                spec,
                grid.atr_4h_dec[r],
                grid.ch12_high_dec[r],
                grid.ch12_low_dec[r],
            )
        )
    return sigs


def account(tape, sigs, path, name, *, verify=False):
    def run(engine):
        return run_l3_account(
            tape, sigs, path, policy_name=name, start_ms=OOS_START_MS, engine=engine
        )

    fast = run("fast")
    audit = None
    if verify:
        native = run("lifecycle")
        keys = (
            "final_nav",
            "filled_trades",
            "gross_usdt",
            "fees_usdt",
            "displaced_signals",
            "funding_usdt",
            "impact_usdt",
        )
        if any(fast.metrics[k] != native.metrics[k] for k in keys):
            raise ValueError(f"L3 lifecycle mismatch {name}")
        for f, d in zip(fast.trades, native.trades, strict=True):
            if (f.decision_ms, f.net_usdt, f.gross_usdt, f.fees_usdt) != (
                d.decision_ms,
                d.net_usdt,
                d.gross_usdt,
                d.fees_usdt,
            ):
                raise ValueError(f"L3 Decimal trade mismatch {name} {f.decision_ms}")
        audit = dict(policy=name, mismatches=0, **{k: native.metrics[k] for k in keys})
    return fast, audit
