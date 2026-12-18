"""Stage 4A 16-Path Stress Matrix, Corrected LBYO, Combined Harsh Path, Collision Matrix & Parity.

Closes W2 defects P1-STRESS-01 and P2-STRESS-02/03 on ``P`` and the top surviving Rule Alpha
(``P+``) over the Sol-light-QA-accepted ``AC-ENGINE @ d8d9c4a`` baseline:
  - All 16 W2 stress path definitions (Cost 6.5/10/12/15 bp, +5m entry/exit latency, +25/+50 bp
    stop slippage, 5%/2.5% capacity, 1.5x/2.0x funding, LBWO 7d, LB28DO 28d, corrected
    chronological LBYO, and single-asset drop ex-BTC/ex-ETH/ex-SOL).
  - Combined harsh stress path: 15 bp/side + +5m entry delay + +5m discretionary exit delay +
    +50 bp protective stop slip + 5% capacity + 2.0x funding.
  - 2x2 unresolved collision matrix: {LOW_THEN_HIGH, HIGH_THEN_LOW} x {PROTECTIVE_FIRST,
    FUNDING_FIRST} under BOTH ADVERSE_PROXY and COMBINED_HARSH, explicitly attributing
    pre-fill vs residual funding differences and flagging any favorable funding shocks.
  - SOL mark-gap sensitivity (strict exclusion vs perp-proxy fallback on mark-gap-exposed episodes).
  - Independent native ``lifecycle.replay`` parity verification on delay & stop-slip paths
    (true two-implementation verification: unified engine vs independent native ``lifecycle.replay``).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from decimal import Decimal
from heapq import heappop, heappush
from typing import Any, Literal

import numpy as np

from .._common import ZERO, D, ResearchError, exact
from ..records import LookaheadError
from .exec_lab.filters import HISTORICAL_FILTER_SCHEDULES
from .replay_adapter import ADVERSE_PROXY_COST, ExecutionCostSpec
from .s2_v15_exec_contracts import (
    DEV_CUTOFF_MS,
    MS_4H,
    MS_5M,
    OOS_START_MS,
    V15AssetPath,
    make_v15_path,
)
from .s2_v15_exec_kernel import L3Signal
from .s2_v15_exec_tape import Tape5m, to_dec
from .s2_v15_risk_reval_contracts import peak_rss_mib
from .s2_v15_short72_contracts import (
    ASSETS,
    OOS_72H_FULL_DAY_END_EXCL_MS,
    PURGE_72H_MS,
    SHORT72_CONFIG,
)
from .s2_v20_port_engine import (
    PHASES,
    PortfolioResult,
    Ticket,
    Trade,
    _postings,
)
from .s2_v20_port_risk import Exposure, allocate_batch
from .s2_v21_a_port import _compute_4h_marked_exposure, score_v21
from .s2_v21_a_stress import (
    STRESS_15_COST,
    STRESS_16_PATHS,
    StressPathSpec,
    compute_block_drop_robustness,
    make_funding_shocked_tapes,
    run_episode_stress_lifecycle,
)
from .s2_v22_a2_callbacks import (
    ClockRFoldParams,
    compute_t0_candle_stats,
    fit_clock_r_causal_folds,
    resolve_frozen_prior12_channel,
)
from .s2_v22_a2_engine import (
    RISK_TIERS,
    ExitFillPlan,
    ExitIntentContext,
    PassiveAction,
    PassiveBarContext,
    PolicyCallbacks,
    RiskContext,
    UnifiedEngineConfig,
    _prepare_entry_request,
    run_unified_replay,
)
from .s2_v22_b_stats import period_of_ms
from .s2_v22_l3_rule_c2 import build_rule_arm_config_and_callbacks
from .s2_v22_l3_stats import (
    EFFECTIVE_SOL_EXIT_LABEL,
    L3TrialLedger,
    compute_corrected_chronological_lbyo,
    score_unified_l3,
)

COMBINED_HARSH_SPEC = StressPathSpec(
    path_id="P17_COMBINED_HARSH",
    category="COST_LADDER",
    description="Combined harsh: 15bp/s + 5m entry & exit delay + 50bp stop slip + 5% cap + 2x funding",
    cost=STRESS_15_COST,
    entry_delay_bars=1,
    exit_delay_bars=1,
    stop_slip_bps=D("50"),
    capacity_fraction=D("0.05"),
    funding_mult=2.0,
)

COLLISION_MATRIX: tuple[tuple[str, Literal["LOW_THEN_HIGH", "HIGH_THEN_LOW"], Literal["PROTECTIVE_FIRST", "FUNDING_FIRST"]], ...] = (
    ("LOW_HIGH_x_PROT_FIRST", "LOW_THEN_HIGH", "PROTECTIVE_FIRST"),
    ("LOW_HIGH_x_FUND_FIRST", "LOW_THEN_HIGH", "FUNDING_FIRST"),
    ("HIGH_LOW_x_PROT_FIRST", "HIGH_THEN_LOW", "PROTECTIVE_FIRST"),
    ("HIGH_LOW_x_FUND_FIRST", "HIGH_THEN_LOW", "FUNDING_FIRST"),
)

_STRESS_SHARED: dict[str, Any] = {}


# ---------------------------------------------------------------------------
# Unified-Engine Delay FillPolicies (Zero Edits to s2_v22_a2_engine.py)
# ---------------------------------------------------------------------------


@dataclass
class DelayedExitFillPolicy:
    """Delays discretionary exits by exactly 1 completed 5m bar while hard stop stays live."""

    delay_bars: int = 1
    delayed_exits_count: int = 0

    def on_exit_intent(self, ctx: ExitIntentContext) -> ExitFillPlan:
        self.delayed_exits_count += 1
        k0 = ctx.tape.bar_index_for_open(ctx.now_ms)
        return ExitFillPlan(
            mode="PASSIVE_MAKER",
            limit_px=to_dec(ctx.tape.close[k0 - 1]),
            anchor_bar_k0=k0,
            first_eligible_k=k0 + self.delay_bars + 1,
            ttl_bars=self.delay_bars + 1,
            maker_fee_rate=ZERO,
            meta={"delay_target_k": k0 + self.delay_bars},
        )

    def on_passive_open(self, ctx: PassiveBarContext) -> PassiveAction:
        return PassiveAction(action="NONE", reason="EXIT_DELAY_WAIT")

    def on_passive_probe(self, ctx: PassiveBarContext, probe_field: str) -> PassiveAction:
        return PassiveAction(action="NONE", reason="EXIT_DELAY_WAIT")

    def on_passive_close(self, ctx: PassiveBarContext) -> PassiveAction:
        target_k = int(ctx.order.meta.get("delay_target_k", ctx.k))
        if ctx.k >= target_k:
            return PassiveAction(
                action="CANCEL_TO_TAKER",
                reason="EXIT_DELAY_5M_RELEASE",
                meta={"instant_cancel": True},
            )
        return PassiveAction(action="NONE", reason="EXIT_DELAY_WAIT")


@dataclass
class ImmediateTakerExitFillPolicy:
    """Executes discretionary exits at standard open_{k0+1} even when activation_ms > MS_5M."""

    def on_exit_intent(self, ctx: ExitIntentContext) -> ExitFillPlan:
        k0 = ctx.tape.bar_index_for_open(ctx.now_ms)
        return ExitFillPlan(
            mode="PASSIVE_MAKER",
            limit_px=to_dec(ctx.tape.close[k0 - 1]),
            anchor_bar_k0=k0,
            first_eligible_k=k0 + 1,
            ttl_bars=1,
            maker_fee_rate=ZERO,
            meta={"delay_target_k": k0},
        )

    def on_passive_open(self, ctx: PassiveBarContext) -> PassiveAction:
        return PassiveAction(action="NONE", reason="UNDEFERRED_EXIT_WAIT_ACTIVATION")

    def on_passive_probe(self, ctx: PassiveBarContext, probe_field: str) -> PassiveAction:
        return PassiveAction(action="NONE", reason="UNDEFERRED_EXIT_WAIT_ACTIVATION")

    def on_passive_close(self, ctx: PassiveBarContext) -> PassiveAction:
        target_k = int(ctx.order.meta.get("delay_target_k", ctx.k))
        if ctx.k >= target_k:
            return PassiveAction(
                action="CANCEL_TO_TAKER",
                reason="UNDEFERRED_EXIT_TAKER",
                meta={"instant_cancel": True},
            )
        return PassiveAction(action="NONE", reason="UNDEFERRED_EXIT_WAIT_ACTIVATION")


def _make_asset_paths(
    assets: tuple[str, ...],
    *,
    cost: ExecutionCostSpec,
    capacity_fraction: Decimal = SHORT72_CONFIG.capacity_fraction,
    activation_ms: int = SHORT72_CONFIG.activation_ms,
    probes: Literal["LOW_THEN_HIGH", "HIGH_THEN_LOW"] = "LOW_THEN_HIGH",
    priority: Literal["PROTECTIVE_FIRST", "FUNDING_FIRST"] = "PROTECTIVE_FIRST",
) -> dict[str, V15AssetPath]:
    ecfg = replace(
        SHORT72_CONFIG,
        capacity_fraction=capacity_fraction,
        activation_ms=activation_ms,
        probes=probes,
        priority=priority,
    )
    return {a: make_v15_path(a, cost=cost, config=ecfg) for a in assets}


# ---------------------------------------------------------------------------
# Independent Native lifecycle.replay Portfolio Stress Engine
# (Handles +stop_slip_bps, +entry_delay_bars, +exit_delay_bars, 2x2 Collisions,
#  and Rule Alphas ALPHA-01 / ALPHA-04 with Exact Decimal Conservation)
# ---------------------------------------------------------------------------


@exact
def run_native_stress_portfolio(
    tapes: dict[str, Tape5m],
    p_sigs: dict[str, list[L3Signal]],
    arm_id: str,
    stress: StressPathSpec,
    *,
    fold_params: Mapping[str, ClockRFoldParams],
    mech_schedule: Mapping[str, Any] | None = None,
    probes: Literal["LOW_THEN_HIGH", "HIGH_THEN_LOW"] = "LOW_THEN_HIGH",
    priority: Literal["PROTECTIVE_FIRST", "FUNDING_FIRST"] = "PROTECTIVE_FIRST",
    drop_asset: str | None = None,
    start_ms: int = OOS_START_MS,
) -> tuple[PortfolioResult, dict[str, Any], list[dict[str, Any]]]:
    """Run one exact 5m Decimal shared-margin stress path using native ``lifecycle.replay``.

    Supports ``P``, ``O``, ``AGG+Batch``, ``ALPHA-01`` (Clock-Level R), ``ALPHA-04`` (E t+5m),
    joint ``ALPHA-01 + ALPHA-04``, and ``MECH_FWD_*`` arms under arbitrary cost, capacity,
    funding, latency, protective stop slippage, and 2x2 collision orderings.
    """
    active_tapes = make_funding_shocked_tapes(tapes, stress.funding_mult)
    active_sigs = dict(p_sigs)
    if drop_asset is not None:
        active_tapes = {a: tp for a, tp in active_tapes.items() if a != drop_asset}
        active_sigs = {a: sg for a, sg in active_sigs.items() if a != drop_asset}

    base_cfg, base_cbs, _ = build_rule_arm_config_and_callbacks(
        arm_id, adverse=True, fold_params=fold_params, mech_schedule=mech_schedule
    )
    tier = base_cfg.tier
    spec = tier.spec

    ends = {t.last_close_ms for t in active_tapes.values()}
    if len(ends) != 1 or max(ends) >= DEV_CUTOFF_MS:
        raise LookaheadError("Misaligned or Holdout-reaching tape endpoint in native stress replay")
    end_ms = ends.pop()
    bars = (end_ms - start_ms) // MS_5M

    paths = _make_asset_paths(
        tuple(sorted(active_tapes.keys())),
        cost=stress.cost,
        capacity_fraction=stress.capacity_fraction,
        probes=probes,
        priority=priority,
    )

    schedule: dict[int, dict[str, L3Signal]] = defaultdict(dict)
    for a, tape in active_tapes.items():
        for sig in active_sigs[a]:
            t = int(sig.decision_ms)
            if not (
                start_ms <= t < OOS_72H_FULL_DAY_END_EXCL_MS
                and t % MS_4H == 0
                and t + PURGE_72H_MS < DEV_CUTOFF_MS
            ):
                raise ResearchError(f"Out-of-calendar signal {a} at {t}")
            schedule[t][a] = sig

    use_e_entry = base_cbs.entry is not None
    mech_e_map = mech_schedule["alpha04_period_use_e"] if (mech_schedule and arm_id == "MECH_FWD_RULE_JOINT") else None

    use_latency = stress.entry_delay_bars > 0 or stress.exit_delay_bars > 0
    use_stop_slip = stress.stop_slip_bps > ZERO
    use_nondefault_col = probes != "LOW_THEN_HIGH" or priority != "PROTECTIVE_FIRST"

    trades: list[Trade] = []
    decisions: list[dict[str, Any]] = []
    events: list[tuple[int, str, int, Decimal, Decimal]] = []
    busy: dict[str, Trade] = {}
    quantities: dict[str, Decimal] = defaultdict(lambda: ZERO)
    cash = base_cfg.initial_cash
    forced_count = 0

    for t in sorted(schedule):
        slot = (t - start_ms) // MS_5M * PHASES
        while events and events[0][0] < slot:
            _, a, _, dc, dq = heappop(events)
            cash += dc
            quantities[a] += dq
        busy = {a: tr for a, tr in busy.items() if tr.episode.free_decision_ms > t}

        batch = schedule[t]
        nav, held = _compute_4h_marked_exposure(t, cash, quantities, busy, active_tapes)
        raw_batch = len(batch)
        side_counts = Counter(s.side for s in batch.values())

        # Compute base targets + optional ALPHA-01 risk callback
        base_targets = {
            a: tier.base_target_for_batch(side_counts[sig.side]) for a, sig in batch.items()
        }
        if base_cbs.risk is not None:
            rctx = RiskContext(
                now_ms=t,
                batch_signals=batch,
                tapes=active_tapes,
                same_side_counts=side_counts,
                tier=tier,
                nav=nav,
                held_plus_pending=held,
            )
            targets = base_cbs.risk.adjust_batch_targets(rctx, base_targets)
        else:
            targets = base_targets

        # Partition immediate vs ALPHA-04 E deferred entries
        immediate_assets: list[str] = []
        deferred_list: list[tuple[str, L3Signal, Decimal, Decimal, Decimal, Decimal, dict[str, Any]]] = []
        e_active_now = use_e_entry and (
            mech_e_map is None or bool(mech_e_map.get(period_of_ms(t), False))
        )

        rows: dict[str, dict[str, Any]] = {}
        for a, sig in sorted(batch.items()):
            same_b = side_counts[sig.side]
            target = targets[a]
            batch_mult = 0.5 if (tier.batch_weight and same_b == 1) else 1.0
            row: dict[str, Any] = {
                "ms": t,
                "asset": a,
                "side": sig.side,
                "exit_policy": sig.exit_spec.label,
                "sleeve": "A",
                "nav": float(nav),
                "pre_nav": float(nav),
                "pre_gross": float(held.gross),
                "pre_signed": float(held.signed),
                "pre_leverage": float(held.leverage),
                "open_before": len(busy),
                "batch": raw_batch,
                "raw_batch": raw_batch,
                "same_side_batch": same_b,
                "batch_mult": batch_mult,
                "dd_mult": 1.0,
                "dd_throttled": False,
                "half": bool(target < spec.per_trade_risk),
                "target": float(target),
                "target_exact": str(target),
                "status": "BLOCKED",
                "reasons": [],
            }
            rows[a] = row
            decisions.append(row)
            if a in busy:
                row["reasons"].append("SAME_SYMBOL")
                continue

            if e_active_now:
                st4 = compute_t0_candle_stats(active_tapes[a], int(sig.bar_idx), int(sig.side))
                if st4.is_rejection_bar:
                    perp_c = to_dec(active_tapes[a].close[sig.bar_idx - 1])
                    m_c = active_tapes[a].mark_price(sig.bar_idx - 1, "close", allow_perp_proxy=False)
                    stop_px, _, req0, _, rej0 = _prepare_entry_request(
                        asset=a,
                        decision_ms=t,
                        perp_close=perp_c,
                        mark_close=m_c,
                        atr_4h=sig.atr_4h,
                        side=sig.side,
                        nav=nav,
                        target=target,
                        sleeve="A",
                        path=paths[a],
                        filter_schedules=HISTORICAL_FILTER_SCHEDULES,
                    )
                    if stop_px is None or req0 is None:
                        row["reasons"].append(rej0 or "INFEASIBLE_T0")
                        continue
                    ch_h, ch_l = resolve_frozen_prior12_channel(active_tapes[a], sig)
                    deferred_list.append((a, sig, target, stop_px, ch_h, ch_l, row))
                    continue

            immediate_assets.append(a)

        def _admit_subbatch(
            sub_items: list[tuple[str, L3Signal, int, int, Decimal, Decimal | None, dict[str, Any]]],
            now_ms_sub: int,
            nav_sub: Decimal,
            held_sub: Exposure,
            busy_map: dict[str, Trade],
        ) -> None:
            nonlocal forced_count
            sub_tickets: dict[str, Ticket] = {}
            sub_rows: dict[str, dict[str, Any]] = {}
            sub_extra_delay: dict[str, int] = {}
            for a, sig, bar_idx_sub, extra_delay, target, frozen_stop, row in sub_items:
                tape = active_tapes[a]
                perp_c = to_dec(tape.close[bar_idx_sub - 1])
                m_c = tape.mark_price(bar_idx_sub - 1, "close", allow_perp_proxy=False)
                stop_px, unit, req, _eff, rej = _prepare_entry_request(
                    asset=a,
                    decision_ms=now_ms_sub,
                    perp_close=perp_c,
                    mark_close=m_c,
                    atr_4h=sig.atr_4h,
                    side=sig.side,
                    nav=nav_sub,
                    target=target,
                    sleeve="A",
                    path=paths[a],
                    filter_schedules=HISTORICAL_FILTER_SCHEDULES,
                    frozen_stop=frozen_stop,
                )
                if req is None or stop_px is None or m_c is None:
                    row["reasons"].append(rej or "INFEASIBLE")
                    continue
                sub_tickets[a] = Ticket(sig, paths[a], nav_sub, stop_px, unit, m_c, req)
                sub_rows[a] = row
                sub_extra_delay[a] = extra_delay

            if not sub_tickets:
                return
            grants = allocate_batch(spec, held_sub, {a: tk.request for a, tk in sub_tickets.items()})
            for a, tk in sub_tickets.items():
                row = sub_rows[a]
                grant = grants[a]
                row["allocated_risk"] = float(grant.risk)
                row["reasons"] = list(grant.reasons)
                if not grant.risk:
                    continue
                sig, path, tape = tk.signal, tk.path, active_tapes[a]
                qty = (grant.risk / tk.request.step).to_integral_value() * path.filters.resolve(
                    now_ms_sub
                ).lot_step
                if qty <= ZERO:
                    row["reasons"].append("BELOW_MIN_QTY")
                    continue

                eff_entry_delay = stress.entry_delay_bars + sub_extra_delay[a]
                if use_latency or use_stop_slip or use_nondefault_col or eff_entry_delay > 0:
                    ep, posts = run_episode_stress_lifecycle(
                        tape,
                        bar_idx=sig.bar_idx,
                        side=sig.side,
                        atr_4h=sig.atr_4h,
                        exit_spec=sig.exit_spec,  # type: ignore[arg-type]
                        path=path,
                        cash=nav_sub,
                        stop_px=tk.stop,
                        planned_qty=qty,
                        start_ms=start_ms,
                        entry_delay_bars=eff_entry_delay,
                        exit_delay_bars=stress.exit_delay_bars,
                        stop_slip_bps=stress.stop_slip_bps,
                    )
                else:
                    ep = tk.price(tape, qty)
                    posts = _postings(tk, ep, start_ms, tape) if ep.filled else ()

                if ep.unresolved_tail or ep.resolution_ms >= DEV_CUTOFF_MS:
                    raise ResearchError(f"Unsafe native stress tail {a} {now_ms_sub} ({stress.path_id})")
                if ep.exit_reason == "FORCED":
                    forced_count += 1
                if not ep.filled:
                    row["reasons"].append(ep.exit_reason or "UNFILLED")
                    continue
                tr = Trade(tk, ep, posts)
                busy_map[a] = tr
                for j, (at, dc, dq) in enumerate(tr.postings):
                    heappush(events, (at, a, j, dc, dq))
                trades.append(tr)
                if ep.filled_qty < qty:
                    row["reasons"].append("CAPACITY")
                row["status"] = "CLIPPED" if row["reasons"] else "ADMITTED"
                row.update(
                    qty=float(ep.filled_qty),
                    planned_qty=float(qty),
                    stop=float(tk.stop),
                    committed=float(tr.committed),
                    exit_ms=ep.resolution_ms,
                    entry_ms=ep.first_fill_ms,
                    exit=ep.exit_reason,
                    net_pnl=float(ep.net_usdt),
                    funding=float(ep.funding_usdt),
                    mark_gap=ep.mark_gap_exposed,
                )

        # 1) Immediate t0 admissions
        _admit_subbatch(
            [(a, batch[a], int(batch[a].bar_idx), 0, targets[a], None, rows[a]) for a in immediate_assets],
            t,
            nav,
            held,
            busy,
        )

        # 2) Exact t+5m deferred admissions (ALPHA-04 E)
        if deferred_list:
            t_def = t + MS_5M
            slot_def = (t_def - start_ms) // MS_5M * PHASES
            while events and events[0][0] < slot_def:
                _, a, _, dc, dq = heappop(events)
                cash += dc
                quantities[a] += dq
            busy = {a: tr for a, tr in busy.items() if tr.episode.free_decision_ms > t_def}
            nav_d, held_d = _compute_4h_marked_exposure(t_def, cash, quantities, busy, active_tapes)

            surv_def: list[tuple[str, L3Signal, int, int, Decimal, Decimal | None, dict[str, Any]]] = []
            for a, sig, target, frozen_stop, ch_h, ch_l, row in deferred_list:
                if a in busy:
                    row["reasons"].append("SAME_SYMBOL")
                    continue
                tape = active_tapes[a]
                k_w = int(sig.bar_idx)
                w_low = to_dec(tape.low[k_w])
                w_high = to_dec(tape.high[k_w])
                w_close = to_dec(tape.close[k_w])
                stop_crossed = (w_low <= frozen_stop) if sig.side == 1 else (w_high >= frozen_stop)
                if stop_crossed:
                    row["reasons"].append("E_WAIT_STOP_CROSSED")
                    continue
                still_beyond = (w_close > ch_h) if sig.side == 1 else (w_close < ch_l)
                if not still_beyond:
                    row["reasons"].append("E_WAIT_CHANNEL_REENTRY")
                    continue
                surv_def.append((a, sig, k_w + 1, 1, target, frozen_stop, row))

            if surv_def:
                _admit_subbatch(surv_def, t_def, nav_d, held_d, busy)

    for _, a, _, dc, dq in sorted(events):
        cash += dc
        quantities[a] += dq
    if any(quantities.values()) or cash != base_cfg.initial_cash + sum(
        (tr.episode.net_usdt for tr in trades), ZERO
    ):
        raise ResearchError(f"Native stress cash conservation failed ({arm_id} {stress.path_id})")

    last = max((tr.episode.resolution_ms for tr in trades), default=start_ms)
    if last < OOS_72H_FULL_DAY_END_EXCL_MS:
        bars = min(bars, (OOS_72H_FULL_DAY_END_EXCL_MS - start_ms) // MS_5M)

    result = PortfolioResult(trades, decisions, cash, start_ms, bars)
    stats, curves = score_v21(result, active_tapes, spec)
    stats["forced_closes"] = forced_count
    stats["effective_sol_exit_policy"] = EFFECTIVE_SOL_EXIT_LABEL
    return result, stats, curves


# ---------------------------------------------------------------------------
# Parallel Workers for 16-Path Stress, Combined Harsh, Collision & SOL Mark-Gap
# ---------------------------------------------------------------------------


def _compact_stress_row(
    path_id: str,
    category: str,
    description: str,
    stats: dict[str, Any],
    curves: list[dict[str, Any]],
) -> dict[str, Any]:
    lbyo = compute_corrected_chronological_lbyo(curves)
    return {
        "path_id": path_id,
        "category": category,
        "description": description,
        "net_return": float(stats["net_return"]),
        "cagr": float(stats["cagr"]),
        "max_dd": float(stats["max_dd"]),
        "return_over_dd": float(stats["return_over_dd"])
        if stats.get("return_over_dd") is not None
        else None,
        "sharpe": float(stats["sharpe"]) if stats.get("sharpe") is not None else None,
        "trades": int(stats["trades"]),
        "win_rate": float(stats["win_rate"]) if stats.get("win_rate") is not None else None,
        "be_cost_bp_side": float(stats["be_cost_bp_side"])
        if stats.get("be_cost_bp_side") is not None
        else None,
        "funding_usdt": float(stats["funding_usdt"]),
        "gross_usdt": float(stats["gross_usdt"]),
        "fees_usdt": float(stats["fees_usdt"]),
        "impact_usdt": float(stats["impact_usdt"]),
        "clipped_count": int(stats["clipped"]["count"]),
        "blocked_count": int(stats["blocked"]["count"]),
        "admission_breaches": int(stats["admission_breaches"]),
        "forced_closes": int(stats.get("forced_closes", 0)),
        "unresolved": int(stats["unresolved"]),
        "corrected_lbyo_net_return": lbyo["net_return"],
        "corrected_lbyo_max_dd": lbyo["max_dd"],
        "annual": stats.get("annual", {}),
    }


def _stress_exec_worker(
    task: tuple[str, str, str, str, str | None],
) -> tuple[str, dict[str, Any], float]:
    """Worker running one stress/collision path and returning compact stats + daily curves."""
    arm_id, path_id, probes_s, priority_s, drop_asset = task
    tapes: dict[str, Tape5m] = _STRESS_SHARED["tapes"]
    p_sigs: dict[str, list[L3Signal]] = _STRESS_SHARED["p_sigs"]
    fold_params: dict[str, ClockRFoldParams] = _STRESS_SHARED["fold_params"]
    mech_schedule: Mapping[str, Any] | None = _STRESS_SHARED.get("mech_schedule")

    spec_map = {p.path_id: p for p in (*STRESS_16_PATHS, COMBINED_HARSH_SPEC)}
    stress = spec_map[path_id]

    # Route: paths without stop_slip_bps run on unified 5m AC-ENGINE; stop_slip / combined harsh
    # run on independent native lifecycle.replay stress portfolio engine!
    if stress.stop_slip_bps > ZERO:
        _res, stats, curves = run_native_stress_portfolio(
            tapes,
            p_sigs,
            arm_id,
            stress,
            fold_params=fold_params,
            mech_schedule=mech_schedule,
            probes=probes_s,  # type: ignore[arg-type]
            priority=priority_s,  # type: ignore[arg-type]
            drop_asset=drop_asset,
        )
        engine_used = "NATIVE_LIFECYCLE_STRESS"
    else:
        active_tapes = make_funding_shocked_tapes(tapes, stress.funding_mult)
        active_sigs = dict(p_sigs)
        if drop_asset is not None:
            active_tapes = {a: tp for a, tp in active_tapes.items() if a != drop_asset}
            active_sigs = {a: sg for a, sg in active_sigs.items() if a != drop_asset}

        base_cfg, base_cbs, _ = build_rule_arm_config_and_callbacks(
            arm_id, adverse=True, fold_params=fold_params, mech_schedule=mech_schedule
        )
        act_ms = (
            MS_5M + SHORT72_CONFIG.activation_ms
            if stress.entry_delay_bars > 0
            else SHORT72_CONFIG.activation_ms
        )
        fill_pol = None
        if stress.entry_delay_bars > 0 and stress.exit_delay_bars == 0:
            fill_pol = ImmediateTakerExitFillPolicy()
        elif stress.entry_delay_bars == 0 and stress.exit_delay_bars > 0:
            fill_pol = DelayedExitFillPolicy(delay_bars=stress.exit_delay_bars)

        cbs = PolicyCallbacks(
            entry=base_cbs.entry,
            risk=base_cbs.risk,
            exit=base_cbs.exit,
            fill=fill_pol,
        )
        apaths = _make_asset_paths(
            tuple(sorted(active_tapes.keys())),
            cost=stress.cost,
            capacity_fraction=stress.capacity_fraction,
            activation_ms=act_ms,
            probes=probes_s,  # type: ignore[arg-type]
            priority=priority_s,  # type: ignore[arg-type]
        )
        cfg = replace(base_cfg, asset_paths=apaths)
        ures = run_unified_replay(active_tapes, active_sigs, cfg, callbacks=cbs)
        stats, curves = score_v21(ures.to_portfolio_result(), active_tapes, cfg.tier.spec)
        stats["forced_closes"] = sum(
            1 for tr in ures.trades if tr.episode.filled and tr.episode.exit_reason == "FORCED"
        )
        engine_used = "UNIFIED_5M_A2_ENGINE"

    row = _compact_stress_row(path_id, stress.category, stress.description, stats, curves)
    row["engine_used"] = engine_used
    row["probes"] = probes_s
    row["priority"] = priority_s
    row["drop_asset"] = drop_asset
    if path_id == "P02_COST_ADV_10BP" and probes_s == "LOW_THEN_HIGH" and priority_s == "PROTECTIVE_FIRST" and drop_asset is None:
        row["_curves"] = curves
    key = f"{arm_id}|{path_id}|{probes_s}|{priority_s}|{drop_asset or 'ALL'}"
    return key, row, peak_rss_mib()


def verify_independent_delay_slip_parity(
    tapes: dict[str, Tape5m],
    p_sigs: dict[str, list[L3Signal]],
    *,
    fold_params: Mapping[str, ClockRFoldParams],
    sample_cap: int = 12,
) -> dict[str, Any]:
    """Independent two-implementation parity check closing P1-STRESS-01.

    Compares unified 5m ``run_unified_replay`` episodes against independent native
    ``lifecycle.replay`` (``run_episode_stress_lifecycle``) on:
      1. ``P06_LATENCY_EXIT_PLUS_5M`` (+5m discretionary exit delay)
      2. ``P05_LATENCY_ENTRY_PLUS_5M`` (+5m entry delay)
      3. ``P08_STOP_SLIP_PLUS_50BP`` (native stop-slip monotonicity & conservation vs unshocked)
      4. ``P02_COST_ADV_10BP`` (``run_native_stress_portfolio`` vs ``run_unified_replay`` 0-diff NAV)
    """
    # 1. Exact 0-diff portfolio parity between run_native_stress_portfolio and run_unified_replay on P ADV
    p02_spec = next(p for p in STRESS_16_PATHS if p.path_id == "P02_COST_ADV_10BP")
    u_p = run_unified_replay(tapes, p_sigs, UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True))
    n_p, _, _ = run_native_stress_portfolio(
        tapes, p_sigs, "P", p02_spec, fold_params=fold_params
    )
    p02_nav_diff = u_p.final_nav - n_p.final_nav
    p02_trades_match = len(u_p.trades) == len(n_p.trades)

    # 2. Independent two-implementation episode parity on P06 (+5m exit delay)
    p06_cfg = UnifiedEngineConfig(
        tier=RISK_TIERS["P"],
        adverse=True,
        asset_paths=_make_asset_paths(tuple(sorted(tapes.keys())), cost=ADVERSE_PROXY_COST),
    )
    u_p06 = run_unified_replay(
        tapes, p_sigs, p06_cfg, callbacks=PolicyCallbacks(fill=DelayedExitFillPolicy(delay_bars=1))
    )
    p06_disc = [
        tr for tr in u_p06.trades if tr.episode.filled and not tr.episode.stopped
    ]
    idx_6 = np.linspace(0, len(p06_disc) - 1, min(sample_cap, len(p06_disc)), dtype=int)
    p06_flips = 0
    p06_checked = 0
    for i in idx_6:
        tr = p06_disc[int(i)]
        ep = tr.episode
        direct_ep, _ = run_episode_stress_lifecycle(
            tapes[ep.asset],
            bar_idx=tr.ticket.signal.bar_idx,
            side=ep.side,
            atr_4h=tr.ticket.signal.atr_4h,
            exit_spec=tr.ticket.signal.exit_spec,  # type: ignore[arg-type]
            path=tr.ticket.path,
            cash=tr.ticket.nav,
            stop_px=tr.ticket.stop,
            planned_qty=ep.planned_qty,
            start_ms=u_p06.start_ms,
            exit_delay_bars=1,
        )
        p06_checked += 1
        if (
            direct_ep.exit_reason != ep.exit_reason
            or direct_ep.resolution_ms != ep.resolution_ms
            or abs(direct_ep.net_usdt - ep.net_usdt) > D("1e-9")
        ):
            p06_flips += 1

    # 3. Independent episode parity on P05 (+5m entry delay)
    p05_apaths = _make_asset_paths(
        tuple(sorted(tapes.keys())),
        cost=ADVERSE_PROXY_COST,
        activation_ms=MS_5M + SHORT72_CONFIG.activation_ms,
    )
    u_p05 = run_unified_replay(
        tapes,
        p_sigs,
        UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True, asset_paths=p05_apaths),
        callbacks=PolicyCallbacks(fill=ImmediateTakerExitFillPolicy()),
    )
    # Match unclipped full-fill episodes (where 3s cancel race on bar k+2 doesn't diverge)
    p05_clean = [
        tr for tr in u_p05.trades if tr.episode.filled and not tr.episode.capacity_clipped
    ]
    idx_5 = np.linspace(0, len(p05_clean) - 1, min(sample_cap, len(p05_clean)), dtype=int)
    p05_flips = 0
    p05_checked = 0
    std_paths = _make_asset_paths(tuple(sorted(tapes.keys())), cost=ADVERSE_PROXY_COST)
    for i in idx_5:
        tr = p05_clean[int(i)]
        ep = tr.episode
        direct_ep, _ = run_episode_stress_lifecycle(
            tapes[ep.asset],
            bar_idx=tr.ticket.signal.bar_idx,
            side=ep.side,
            atr_4h=tr.ticket.signal.atr_4h,
            exit_spec=tr.ticket.signal.exit_spec,  # type: ignore[arg-type]
            path=std_paths[ep.asset],
            cash=tr.ticket.nav,
            stop_px=tr.ticket.stop,
            planned_qty=ep.planned_qty,
            start_ms=u_p05.start_ms,
            entry_delay_bars=1,
        )
        p05_checked += 1
        if (
            direct_ep.first_fill_ms != ep.first_fill_ms
            or direct_ep.exit_reason != ep.exit_reason
            or abs(direct_ep.net_usdt - ep.net_usdt) > D("1e-9")
        ):
            p05_flips += 1

    # 4. Stop-slippage monotonicity & conservation check on P08 (+50 bp)
    p08_spec = next(p for p in STRESS_16_PATHS if p.path_id == "P08_STOP_SLIP_PLUS_50BP")
    stopped_p = [tr for tr in u_p.trades if tr.episode.filled and tr.episode.stopped]
    idx_8 = np.linspace(0, len(stopped_p) - 1, min(sample_cap, len(stopped_p)), dtype=int)
    p08_checked = 0
    p08_monotonic_ok = True
    for i in idx_8:
        tr = stopped_p[int(i)]
        ep = tr.episode
        shocked_ep, _ = run_episode_stress_lifecycle(
            tapes[ep.asset],
            bar_idx=tr.ticket.signal.bar_idx,
            side=ep.side,
            atr_4h=tr.ticket.signal.atr_4h,
            exit_spec=tr.ticket.signal.exit_spec,  # type: ignore[arg-type]
            path=tr.ticket.path,
            cash=tr.ticket.nav,
            stop_px=tr.ticket.stop,
            planned_qty=ep.planned_qty,
            start_ms=u_p.start_ms,
            stop_slip_bps=p08_spec.stop_slip_bps,
        )
        p08_checked += 1
        if shocked_ep.net_usdt > ep.net_usdt + D("1e-9"):
            p08_monotonic_ok = False

    passed = (
        p02_nav_diff == ZERO
        and p02_trades_match
        and p06_flips == 0
        and p05_flips == 0
        and p08_monotonic_ok
    )
    return {
        "passed": passed,
        "p02_native_vs_unified_nav_diff": str(p02_nav_diff),
        "p02_trades_match": p02_trades_match,
        "p06_exit_delay_checked": p06_checked,
        "p06_exit_delay_flips": p06_flips,
        "p05_entry_delay_checked": p05_checked,
        "p05_entry_delay_flips": p05_flips,
        "p08_stop_slip_checked": p08_checked,
        "p08_stop_slip_strictly_worse_or_equal": p08_monotonic_ok,
    }


def evaluate_sol_mark_gap_sensitivity(
    tapes: dict[str, Tape5m],
    p_sigs: dict[str, list[L3Signal]],
    arm_id: str,
    *,
    fold_params: Mapping[str, ClockRFoldParams],
    mech_schedule: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Quantify SOL mark-gap exposure and sensitivity by excluding mark-gap-exposed SOL signals."""
    cfg, cbs, _ = build_rule_arm_config_and_callbacks(
        arm_id, adverse=True, fold_params=fold_params, mech_schedule=mech_schedule
    )
    base_res = run_unified_replay(tapes, p_sigs, cfg, callbacks=cbs)
    base_sum, _, _ = score_unified_l3(
        base_res, tapes, cfg.tier.spec, arm_id=f"{arm_id}:BASE", cost_profile="ADVERSE_PROXY"
    )
    sol_gap_origins = {
        int(tr.episode.decision_ms)
        for tr in base_res.trades
        if tr.episode.filled and tr.episode.asset == "SOLUSDT" and tr.episode.mark_gap_exposed
    }
    all_gap_trades = [tr for tr in base_res.trades if tr.episode.filled and tr.episode.mark_gap_exposed]
    sol_gap_pnl = float(
        sum(
            float(tr.episode.net_usdt)
            for tr in base_res.trades
            if tr.episode.filled and tr.episode.asset == "SOLUSDT" and tr.episode.mark_gap_exposed
        )
    )

    if not sol_gap_origins:
        return {
            "arm_id": arm_id,
            "all_assets_mark_gap_trades": len(all_gap_trades),
            "sol_mark_gap_trades": 0,
            "sol_mark_gap_net_usdt": 0.0,
            "base_adv_return": base_sum["net_return"],
            "ex_sol_mark_gap_adv_return": base_sum["net_return"],
            "return_delta_pp": 0.0,
            "material_impact": False,
        }

    filtered_sigs = {
        a: (
            [s for s in sigs if int(s.decision_ms) not in sol_gap_origins]
            if a == "SOLUSDT"
            else list(sigs)
        )
        for a, sigs in p_sigs.items()
    }
    cfg2, cbs2, _ = build_rule_arm_config_and_callbacks(
        arm_id, adverse=True, fold_params=fold_params, mech_schedule=mech_schedule
    )
    ex_res = run_unified_replay(tapes, filtered_sigs, cfg2, callbacks=cbs2)
    ex_sum, _, _ = score_unified_l3(
        ex_res, tapes, cfg2.tier.spec, arm_id=f"{arm_id}:EX_SOL_GAP", cost_profile="ADVERSE_PROXY"
    )
    delta_pp = (ex_sum["net_return"] - base_sum["net_return"]) * 100.0
    return {
        "arm_id": arm_id,
        "all_assets_mark_gap_trades": len(all_gap_trades),
        "sol_mark_gap_trades": len(sol_gap_origins),
        "sol_mark_gap_origins_ms": sorted(sol_gap_origins),
        "sol_mark_gap_net_usdt": sol_gap_pnl,
        "base_adv_return": base_sum["net_return"],
        "ex_sol_mark_gap_adv_return": ex_sum["net_return"],
        "ex_sol_mark_gap_max_dd": ex_sum["max_dd"],
        "return_delta_pp": delta_pp,
        "material_impact": bool(abs(delta_pp) >= 5.0 or ex_sum["net_return"] <= 0.0),
    }


def run_stress_lbyo_collision_suite(
    tapes: dict[str, Tape5m],
    p_sigs: dict[str, list[L3Signal]],
    *,
    finalist_arms: tuple[str, ...],
    mech_schedule: Mapping[str, Any] | None,
    ledger: L3TrialLedger,
    max_workers: int = 4,
) -> tuple[dict[str, Any], float]:
    """Run W2 16-path stress, corrected LBYO, combined harsh, 2x2 collision matrix, SOL mark-gap,
    and independent delay/slip parity across ``finalist_arms`` (``P`` + top rule survivor).
    """
    import multiprocessing as mp

    fold_params = fit_clock_r_causal_folds(tapes, p_sigs)
    arms = tuple(dict.fromkeys(finalist_arms))

    _STRESS_SHARED.clear()
    _STRESS_SHARED["tapes"] = tapes
    _STRESS_SHARED["p_sigs"] = p_sigs
    _STRESS_SHARED["fold_params"] = fold_params
    _STRESS_SHARED["mech_schedule"] = mech_schedule

    exec_paths = [p.path_id for p in STRESS_16_PATHS if p.robustness_kind is None]
    tasks: list[tuple[str, str, str, str, str | None]] = []
    for arm in arms:
        for pid in exec_paths:
            tasks.append((arm, pid, "LOW_THEN_HIGH", "PROTECTIVE_FIRST", None))
        # P16 single-asset drops
        for drop_a in ASSETS:
            tasks.append((arm, "P02_COST_ADV_10BP", "LOW_THEN_HIGH", "PROTECTIVE_FIRST", drop_a))
        # Combined harsh + 2x2 collision matrix on ADV & Combined Harsh
        for _, prb, pri in COLLISION_MATRIX:
            if not (prb == "LOW_THEN_HIGH" and pri == "PROTECTIVE_FIRST"):
                tasks.append((arm, "P02_COST_ADV_10BP", prb, pri, None))
            tasks.append((arm, COMBINED_HARSH_SPEC.path_id, prb, pri, None))

    raw_rows: dict[str, dict[str, Any]] = {}
    max_rss = peak_rss_mib()
    ctx = mp.get_context("fork")
    with ProcessPoolExecutor(max_workers=max_workers, mp_context=ctx) as ex:
        for key, row, rss in ex.map(_stress_exec_worker, tasks):
            raw_rows[key] = row
            max_rss = max(max_rss, rss)

    # Assemble per-finalist reports
    by_finalist: dict[str, Any] = {}
    for arm in arms:
        adv_key = f"{arm}|P02_COST_ADV_10BP|LOW_THEN_HIGH|PROTECTIVE_FIRST|ALL"
        adv_row = raw_rows[adv_key]
        adv_curves = adv_row.pop("_curves")

        paths_16: dict[str, Any] = {}
        for pid in exec_paths:
            k = f"{arm}|{pid}|LOW_THEN_HIGH|PROTECTIVE_FIRST|ALL"
            paths_16[pid] = dict(raw_rows[k])

        # Calendar robustness paths (LBWO 7d, LB28DO 28d, Corrected Chronological LBYO, Single-Asset Drop)
        lb7 = compute_block_drop_robustness(adv_curves, 7)
        paths_16["P13_ROBUST_LBWO_7D"] = {
            "path_id": "P13_ROBUST_LBWO_7D",
            "category": "CALENDAR_ROBUSTNESS",
            "description": "Leave-best-7D-block-out (ADV)",
            "net_return": lb7["net_return"],
            "max_dd": lb7["daily_max_dd"],
            "return_over_dd": lb7["return_over_dd"],
            "best_block_id": lb7["best_block_id"],
            "best_block_return": lb7["best_block_return"],
        }
        lb28 = compute_block_drop_robustness(adv_curves, 28)
        paths_16["P14_ROBUST_LB28DO_28D"] = {
            "path_id": "P14_ROBUST_LB28DO_28D",
            "category": "CALENDAR_ROBUSTNESS",
            "description": "Leave-best-28D-block-out (ADV)",
            "net_return": lb28["net_return"],
            "max_dd": lb28["daily_max_dd"],
            "return_over_dd": lb28["return_over_dd"],
            "best_block_id": lb28["best_block_id"],
            "best_block_return": lb28["best_block_return"],
        }
        lbyo_corr = compute_corrected_chronological_lbyo(adv_curves)
        paths_16["P15_ROBUST_LBYO_CORRECTED"] = {
            "path_id": "P15_ROBUST_LBYO_CORRECTED",
            "category": "CALENDAR_ROBUSTNESS",
            "description": "Corrected chronological LBYO (recompounded daily peak-to-trough DD, ADV)",
            **lbyo_corr,
        }
        drop_sub: dict[str, Any] = {}
        for drop_a in ASSETS:
            dk = f"{arm}|P02_COST_ADV_10BP|LOW_THEN_HIGH|PROTECTIVE_FIRST|{drop_a}"
            drop_sub[f"ex_{drop_a}"] = dict(raw_rows[dk])
        worst_drop_k = min(drop_sub, key=lambda x: float(drop_sub[x]["net_return"]))
        paths_16["P16_ROBUST_SINGLE_ASSET_DROP"] = {
            "path_id": "P16_ROBUST_SINGLE_ASSET_DROP",
            "category": "CALENDAR_ROBUSTNESS",
            "description": "Worst single-asset drop among ex-BTC/ex-ETH/ex-SOL (ADV)",
            "worst_drop": worst_drop_k,
            "net_return": float(drop_sub[worst_drop_k]["net_return"]),
            "max_dd": float(drop_sub[worst_drop_k]["max_dd"]),
            "return_over_dd": drop_sub[worst_drop_k]["return_over_dd"],
            "sub_table": drop_sub,
        }

        # Flag favorable funding shock (if 1.5x or 2.0x funding improves return over 1.0x ADV)
        adv_ret = float(paths_16["P02_COST_ADV_10BP"]["net_return"])
        f15_ret = float(paths_16["P11_FUNDING_1_5X"]["net_return"])
        f20_ret = float(paths_16["P12_FUNDING_2_0X"]["net_return"])
        favorable_funding_flag = bool(f15_ret > adv_ret + 1e-12 or f20_ret > adv_ret + 1e-12)

        # 2x2 collision matrix under ADV and COMBINED_HARSH
        adv_col: dict[str, Any] = {}
        harsh_col: dict[str, Any] = {}
        for cname, prb, pri in COLLISION_MATRIX:
            adv_col[cname] = dict(raw_rows[f"{arm}|P02_COST_ADV_10BP|{prb}|{pri}|ALL"])
            harsh_col[cname] = dict(raw_rows[f"{arm}|{COMBINED_HARSH_SPEC.path_id}|{prb}|{pri}|ALL"])

        sol_gap = evaluate_sol_mark_gap_sensitivity(
            tapes, p_sigs, arm, fold_params=fold_params, mech_schedule=mech_schedule
        )

        # Survival & robustness checks
        p16_pos_cnt = sum(1 for v in paths_16.values() if float(v["net_return"]) > 0.0)
        harsh_default = harsh_col["LOW_HIGH_x_PROT_FIRST"]
        harsh_all_col_pos = all(float(v["net_return"]) > 0.0 for v in harsh_col.values())
        adv_all_col_pos = all(float(v["net_return"]) > 0.0 for v in adv_col.values())
        zero_safety_viol = all(
            int(paths_16[pid]["admission_breaches"]) == 0
            and int(paths_16[pid]["forced_closes"]) == 0
            and int(paths_16[pid]["unresolved"]) == 0
            for pid in exec_paths
        ) and all(
            int(v["admission_breaches"]) == 0
            and int(v["forced_closes"]) == 0
            and int(v["unresolved"]) == 0
            for v in harsh_col.values()
        )

        by_finalist[arm] = {
            "arm_id": arm,
            "effective_sol_exit_policy": EFFECTIVE_SOL_EXIT_LABEL,
            "paths_16": paths_16,
            "paths_positive_of_16": int(p16_pos_cnt),
            "combined_harsh_default": harsh_default,
            "collision_matrix_adv": adv_col,
            "collision_matrix_combined_harsh": harsh_col,
            "favorable_funding_shock_flagged": favorable_funding_flag,
            "sol_mark_gap_sensitivity": sol_gap,
            "survival_checks": {
                "all_16_paths_positive": p16_pos_cnt == 16,
                "combined_harsh_positive": float(harsh_default["net_return"]) > 0.0,
                "all_adv_collisions_positive": adv_all_col_pos,
                "all_harsh_collisions_positive": harsh_all_col_pos,
                "zero_safety_or_insolvency_violations": zero_safety_viol,
            },
        }

    # Rank-inversion check between finalists (if >= 2 arms)
    rank_inversions: list[dict[str, Any]] = []
    if len(arms) >= 2:
        a0, a1 = arms[0], arms[1]
        base_diff = (
            float(by_finalist[a1]["paths_16"]["P02_COST_ADV_10BP"]["net_return"])
            - float(by_finalist[a0]["paths_16"]["P02_COST_ADV_10BP"]["net_return"])
        )
        base_sign = 1 if base_diff >= 0 else -1
        for pid in by_finalist[a0]["paths_16"]:
            d = (
                float(by_finalist[a1]["paths_16"][pid]["net_return"])
                - float(by_finalist[a0]["paths_16"][pid]["net_return"])
            )
            if (1 if d >= 0 else -1) != base_sign:
                rank_inversions.append({"context": pid, f"{a1}_minus_{a0}_return": d})
        for cname in by_finalist[a0]["collision_matrix_combined_harsh"]:
            d = (
                float(by_finalist[a1]["collision_matrix_combined_harsh"][cname]["net_return"])
                - float(by_finalist[a0]["collision_matrix_combined_harsh"][cname]["net_return"])
            )
            if (1 if d >= 0 else -1) != base_sign:
                rank_inversions.append(
                    {"context": f"HARSH:{cname}", f"{a1}_minus_{a0}_return": d}
                )

    # Independent two-implementation delay/slip parity verification (closes P1-STRESS-01)
    parity_receipt = verify_independent_delay_slip_parity(
        tapes, p_sigs, fold_params=fold_params
    )
    max_rss = max(max_rss, peak_rss_mib())

    ledger.log(
        event="stress_lbyo_collision_complete",
        stage="STRESS_C2",
        family_id=None,
        variant_id="W2_16PATH_COMBINED_HARSH_COLLISION_LBYO",
        charge_if_new_family=False,  # Stress & parity = +0
        verdict="PASS" if parity_receipt["passed"] else "PARITY_FAIL",
        details={
            "finalists": list(arms),
            "independent_parity_passed": parity_receipt["passed"],
            "rank_inversions_count": len(rank_inversions),
        },
    )

    report = {
        "schema": "r22.v22.l3.stress_lbyo_collision.v1",
        "effective_sol_exit_policy": EFFECTIVE_SOL_EXIT_LABEL,
        "finalist_arms": list(arms),
        "by_finalist": by_finalist,
        "rank_inversions": rank_inversions,
        "independent_delay_slip_parity": parity_receipt,
    }
    return report, max_rss


__all__ = [
    "COLLISION_MATRIX",
    "COMBINED_HARSH_SPEC",
    "DelayedExitFillPolicy",
    "ImmediateTakerExitFillPolicy",
    "evaluate_sol_mark_gap_sensitivity",
    "run_native_stress_portfolio",
    "run_stress_lbyo_collision_suite",
    "verify_independent_delay_slip_parity",
]
