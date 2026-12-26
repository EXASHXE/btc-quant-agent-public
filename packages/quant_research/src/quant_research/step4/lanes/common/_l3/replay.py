"""V2 chronological replay orchestrator, dual-account twin replay, and E/G/O/X attribution bridge."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Literal

import pandas as pd

from .....studio.engine.intervals import boundaries, scan_into_log
from .....studio.engine.ledger import scalar_risk
from .....studio.engine.tape import PreparedMarketTape, prepare_market_tape
from ....dev_loader import DEV_CUTOFF_MS
from ....universe import (
    VenueStatusRegistry,
    is_after_hard_ceiling,
)
from ..eval_harness import DEFAULT_COST_BP_PER_SIDE, FIVE_MIN_MS, HOUR_MS, FundingLedgerV2
from .execution import execute_slot_intents, invoke_decisions
from .ledger import _settlement_key, _V2ReplayContext
from .models import (
    V2_LEDGER_TOLERANCE_USDT,
    AccountMode,
    AttributionBridgeResult,
    DecisionFn,
    DualAccountReplayResult,
    MarketRuleSchedule,
    ModelRef,
    SafetyDecisionFn,
    SymbolMarginSchedule,
    TapeActionRecord,
    V2ReplayConfig,
    V2ReplayResult,
)


def _active_slots(ctx: _V2ReplayContext) -> Iterator[tuple[int, int]]:
    ceilings = ctx._ceilings
    # A custom venue can change status or settle between arbitrary slots.
    if not ctx._is_simple_active_venue or type(ctx.r_sched) is not MarketRuleSchedule:
        yield from enumerate(ctx.slot_grid)
        return
    slot_grid = ctx.slot_grid
    positions = ctx.positions
    mark_idx = ctx.mark_idx_by_sym
    m_scheds = ctx.valid_m_scheds
    f_checks = ctx.funding_checks
    close_res_bp = ctx.close_reserve_bp
    init_cap = ctx.config.initial_capital_usdt
    risk_rows = ctx.risk_5m_rows
    hourly_rows = ctx.hourly_mtm_rows
    i = 0
    for j in boundaries(
        slot_grid,
        ctx.tape_by_slot,
        ctx.valid_funding_by_sym,
        ctx.config,
        ctx.explicit_dec_set,
        ctx.r_sched,
        ceilings.values(),
    ):
        if not i:
            yield i, slot_grid[i]
            i += 1
        if i > j:
            continue
        # A pending order may expire or execute. Never advance past it.
        # A rejection can add a decision before the next static boundary.
        while (ctx.pending_intents or ctx.retry_symbols) and i < j:
            yield i, slot_grid[i]
            i += 1
        n_block = j - i
        res_scan = None
        if n_block >= 2:
            res_scan = scan_into_log(
                slot_grid[i],
                n_block,
                positions,
                mark_idx,
                m_scheds,
                f_checks,
                ctx.cash_usdt,
                close_res_bp,
                ctx.peak_equity,
                init_cap,
                ceilings,
                risk_rows,
            )
        if res_scan is not None:
            last, eq_max, low_min, hr_min, im_max, lev_max, dd_max, hourly_pts = res_scan
            last_f_ms = slot_grid[j] - 1
            for sym, price in last.items():
                pos = positions[sym]
                pos.last_accounting_mark = price
                pos.last_funding_ms = last_f_ms
            ctx.peak_equity = max(ctx.peak_equity, eq_max)
            ctx.min_adverse_equity = min(ctx.min_adverse_equity, low_min)
            ctx.min_maint_headroom = min(ctx.min_maint_headroom, hr_min)
            ctx.peak_init_margin = max(ctx.peak_init_margin, im_max)
            ctx.peak_leverage = max(ctx.peak_leverage, lev_max)
            ctx.max_adverse_dd_usdt = max(ctx.max_adverse_dd_usdt, dd_max)
            if hourly_pts:
                cash_f = float(ctx.cash_usdt)
                for close_ms, close, low_k, hr_k, lev_k in hourly_pts:
                    pnl = close - ctx.prev_hour_equity
                    hourly_rows.append(
                        {
                            "close_ms": close_ms,
                            "cash_usdt": cash_f,
                            "equity_usdt": close,
                            "bar_pnl_usdt": pnl,
                            "bar_pct": pnl / init_cap,
                            "min_equity_5m_usdt": low_k,
                            "maint_headroom_usdt": hr_k,
                            "leverage": lev_k,
                        }
                    )
                    ctx.prev_hour_equity = close
            i = j
        while i <= j:
            yield i, slot_grid[i]
            i += 1


def simulate_v2_replay(
    config: V2ReplayConfig,
    *,
    raw_5m_perp_by_symbol: Mapping[str, pd.DataFrame],
    raw_5m_mark_by_symbol: Mapping[str, pd.DataFrame],
    funding_by_symbol: Mapping[str, FundingLedgerV2],
    decide: DecisionFn,
    safety_decide: SafetyDecisionFn | None = None,
    model_ref: ModelRef | None = None,
    venue_registry: VenueStatusRegistry | None = None,
    rule_schedule: MarketRuleSchedule | None = None,
    margin_schedules: Mapping[str, SymbolMarginSchedule] | None = None,
    pit_status_by_symbol: Mapping[str, pd.DataFrame] | None = None,
    prepared_tape: PreparedMarketTape | None = None,
    decision_timestamps_ms: Sequence[int] | None = None,
    omitted_cohorts_mask: frozenset[str] | None = None,
    tape_replay_actions: Sequence[TapeActionRecord] | None = None,
) -> V2ReplayResult:
    """One versioned V2 shared event-driven replay engine for Economic and Execution accounts."""
    ctx = _V2ReplayContext(
        config,
        raw_5m_perp_by_symbol=raw_5m_perp_by_symbol,
        raw_5m_mark_by_symbol=raw_5m_mark_by_symbol,
        funding_by_symbol=funding_by_symbol,
        decide=decide,
        safety_decide=safety_decide,
        model_ref=model_ref,
        venue_registry=venue_registry,
        rule_schedule=rule_schedule,
        margin_schedules=margin_schedules,
        pit_status_by_symbol=pit_status_by_symbol,
        prepared_tape=prepared_tape,
        decision_timestamps_ms=decision_timestamps_ms,
        omitted_cohorts_mask=omitted_cohorts_mask,
        tape_replay_actions=tape_replay_actions,
    )

    symbols = ctx.symbols
    positions = ctx.positions

    # Check if an initial decision falls at start_slot (>= authorized_start_ms, before first 5m slot).
    if ctx.slot_grid:
        t_init = ctx.slot_grid[0]
        fire_init = t_init >= ctx.auth_start and (
            (ctx.explicit_dec_set is not None and t_init in ctx.explicit_dec_set)
            or (
                ctx.explicit_dec_set is None
                and config.decision_clock_ms > 0
                and t_init % int(config.decision_clock_ms) == 0
                and any(ctx.perp_idx_by_sym[s].ready(t_init) for s in symbols)
            )
        )
        if fire_init and t_init < ctx.end_cap:
            invoke_decisions(ctx, t_init)

    # Main 5-minute chronological simulation loop.
    pos_items = tuple((sym, positions[sym]) for sym in symbols)
    has_settlements = ctx._has_venue_settlements
    simple_venue = ctx._is_simple_active_venue
    ceilings = ctx._ceilings
    has_any_ceiling = any(c is not None for c in ceilings.values())
    settle_step = ctx.settle_funding_step
    append_risk = ctx.risk_5m_rows.append_values
    init_cap = config.initial_capital_usdt
    dec_clock = int(config.decision_clock_ms)
    explicit_dec = ctx.explicit_dec_set
    retry_clock = ctx.retry_clock
    last_slot_idx = len(ctx.slot_grid) - 1
    end_cap = ctx.end_cap
    mark_idx_by_sym = ctx.mark_idx_by_sym
    valid_m_scheds = ctx.valid_m_scheds
    close_reserve_bp = ctx.close_reserve_bp
    record_violation = ctx.record_violation
    violations = ctx.violations

    for slot_idx, t_slot in _active_slots(ctx):
        t_end = t_slot + FIVE_MIN_MS

        # ---- Phase 1: Raw funding settlements in (last_funding_ms, t_slot] BEFORE equal-time fills ----
        cash_before_phase1 = ctx.cash_usdt
        phase1_debits = 0.0
        for sym, pos in pos_items:
            if abs(pos.qty) > 1e-12:
                phase1_debits += settle_step(sym, pos, pos.last_funding_ms, t_slot)
        pre_fill_debits_only_cash = cash_before_phase1 + phase1_debits

        # ---- Phase 2: Documented non-fill venue settlements at <= t_slot (single-use, non-backdated) ----
        if has_settlements:
            for sym, pos in pos_items:
                if abs(pos.qty) <= 1e-12:
                    continue
                spec = ctx.v_reg.next_settlement_for(
                    sym, int(pos.spell_start_ms or 0), instrument_id=pos.instrument_id
                )
                if (
                    spec is not None
                    and int(spec.settlement_ms) <= t_slot
                    and _settlement_key(sym, spec) not in ctx.consumed_settlements
                ):
                    ctx.apply_venue_settlement(sym, pos, spec)

        # ---- Phase 3: Capture pre-fill state & quarantine trapped unpriceable exposure ----
        may_execute = bool(ctx.pending_intents or ctx.tape_by_slot)
        if may_execute:
            pre_fill_qtys = {sym: pos.qty for sym, pos in pos_items}
            pre_fill_avgs = {sym: pos.avg_entry_price for sym, pos in pos_items}
            pre_fill_mults = {sym: pos.multiplier for sym, pos in pos_items}
        else:
            pre_fill_qtys = pre_fill_avgs = pre_fill_mults = None

        if not simple_venue or has_any_ceiling:
            for sym, pos in pos_items:
                if abs(pos.qty) <= 1e-12:
                    continue
                if simple_venue:
                    ceil = ceilings[sym]
                    if ceil is None or t_slot <= ceil:
                        continue
                    v_reason = "hard_last_active_ceiling_veto"
                else:
                    v_snap_exec = ctx.v_reg.status_at(
                        sym,
                        t_slot,
                        asof_ms=t_slot,
                        expected_instrument_id=pos.instrument_id,
                        check_ceiling=True,
                    )
                    if not (
                        is_after_hard_ceiling(sym, t_slot)
                        or v_snap_exec.status in ("EXPIRED", "DELISTED", "SETTLED")
                    ):
                        continue
                    v_reason = v_snap_exec.reason
                upcoming_spec = (
                    ctx.v_reg.next_settlement_for(sym, t_slot, instrument_id=pos.instrument_id)
                    if has_settlements
                    else None
                )
                if upcoming_spec is None:
                    ctx.unpriceable_invalid = True
                    pos.quarantined_unpriceable = True
                    if pos.quarantine_ms is None:
                        ceil = ceilings[sym]
                        pos.quarantine_ms = int(ceil) if ceil is not None else int(t_slot)
                    record_violation(
                        t_slot,
                        sym,
                        "UNPRICEABLE_HELD_INVENTORY",
                        f"Open inventory {pos.qty} past hard ceiling or delisting ({v_reason}) "
                        "without lawful unwind or documented venue settlement",
                    )

        # ---- Phase 4: Execute pending intents (or frozen tape actions) scheduled for t_slot ----
        slot_fills_applied = execute_slot_intents(ctx, t_slot) if may_execute else []

        # ---- Phase 5: Intrabar raw funding settlements & intrabar venue settlements in (t_slot, t_end) ----
        cash_after_fills = ctx.cash_usdt
        intrabar_debits = 0.0
        t_end_m1 = t_end - 1
        for sym, pos in pos_items:
            if abs(pos.qty) > 1e-12:
                intrabar_debits += settle_step(sym, pos, t_slot, t_end_m1)
                if has_settlements:
                    spec_mid = ctx.v_reg.next_settlement_for(
                        sym, int(pos.spell_start_ms or 0), instrument_id=pos.instrument_id
                    )
                    if (
                        spec_mid is not None
                        and t_slot < int(spec_mid.settlement_ms) < t_end
                        and _settlement_key(sym, spec_mid) not in ctx.consumed_settlements
                    ):
                        ctx.apply_venue_settlement(sym, pos, spec_mid)
        post_fill_debits_only_cash = cash_after_fills + intrabar_debits

        # Phase 6. The scalar ledger evaluates every state reachable within this slot.
        (
            slot_min_eq,
            slot_close_eq,
            slot_min_headroom,
            slot_max_im,
            slot_worst_mm,
            slot_worst_res,
            slot_max_lev,
            worst_state_name,
            missing_extrema,
            unverified,
            breached,
        ) = scalar_risk(
            t_slot,
            t_end,
            symbols,
            positions,
            pre_fill_qtys,
            pre_fill_avgs,
            pre_fill_mults,
            ctx.cash_usdt,
            pre_fill_debits_only_cash,
            post_fill_debits_only_cash,
            slot_fills_applied,
            mark_idx_by_sym,
            valid_m_scheds,
            close_reserve_bp,
            record_violation,
            violations,
        )
        ctx.safety_unverified |= unverified
        ctx.liquidation_or_safety_breached |= breached
        if unverified or breached:
            ctx.certification_valid = False

        ctx.peak_equity = max(ctx.peak_equity, slot_close_eq)
        ctx.min_adverse_equity = min(ctx.min_adverse_equity, slot_min_eq)
        ctx.min_maint_headroom = min(ctx.min_maint_headroom, slot_min_headroom)
        ctx.peak_init_margin = max(ctx.peak_init_margin, slot_max_im)
        ctx.peak_leverage = max(ctx.peak_leverage, slot_max_lev)
        adverse_dd_now = ctx.peak_equity - slot_min_eq
        adverse_dd_now = max(adverse_dd_now, 0.0)
        ctx.max_adverse_dd_usdt = max(ctx.max_adverse_dd_usdt, adverse_dd_now)

        append_risk(
            t_slot,
            t_end,
            float(ctx.cash_usdt),
            float(slot_close_eq),
            float(slot_min_eq),
            float(slot_max_im),
            float(slot_worst_mm),
            float(slot_worst_res),
            float(slot_min_headroom),
            float(slot_max_lev),
            float(adverse_dd_now),
            float(adverse_dd_now / init_cap),
            worst_state_name,
            bool(missing_extrema),
        )

        # Emit hourly MTM at exact UTC hour boundaries or on the final slot.
        if (t_end % HOUR_MS == 0) or (slot_idx == last_slot_idx):
            bar_pnl = float(slot_close_eq - ctx.prev_hour_equity)
            ctx.prev_hour_equity = slot_close_eq
            ctx.hourly_mtm_rows.append(
                {
                    "close_ms": t_end,
                    "cash_usdt": float(ctx.cash_usdt),
                    "equity_usdt": float(slot_close_eq),
                    "bar_pnl_usdt": bar_pnl,
                    "bar_pct": float(bar_pnl / init_cap),
                    "min_equity_5m_usdt": float(slot_min_eq),
                    "maint_headroom_usdt": float(slot_min_headroom),
                    "leverage": float(slot_max_lev),
                }
            )

        # ---- Phase 7: Causal decision invocation at t_end (after 5m bar matures) ----
        if retry_clock and len(ctx.rejection_rows) > ctx.seen_rejections:
            ctx.retry_symbols.update(r["symbol"] for r in ctx.rejection_rows[ctx.seen_rejections :])
            ctx.seen_rejections = len(ctx.rejection_rows)
        is_dec_pt = (
            (bool(ctx.retry_symbols) and t_end % retry_clock == 0)
            or (explicit_dec is not None and t_end in explicit_dec)
            or (explicit_dec is None and dec_clock > 0 and t_end % dec_clock == 0)
        )
        if is_dec_pt and t_end < end_cap and t_end < DEV_CUTOFF_MS:
            invoke_decisions(ctx, t_end)

    return ctx.finalize_and_reconcile()


def _find_first_divergence(
    econ: V2ReplayResult, exec_res: V2ReplayResult
) -> dict[str, Any] | None:
    """Identify the first chronological divergence between paired Economic and Execution accounts."""
    e_att = econ.attempts
    x_att = exec_res.attempts
    if e_att.empty and x_att.empty:
        return None
    e_map: dict[tuple[int, str], dict[str, Any]] = {}
    if not e_att.empty:
        for row in e_att.to_dict(orient="records"):
            e_map[(int(row["slot_open_ms"]), str(row["symbol"]))] = row
    x_map: dict[tuple[int, str], dict[str, Any]] = {}
    if not x_att.empty:
        for row in x_att.to_dict(orient="records"):
            x_map[(int(row["slot_open_ms"]), str(row["symbol"]))] = row

    for key in sorted(set(e_map) | set(x_map)):
        er = e_map.get(key)
        xr = x_map.get(key)
        if er is None or xr is None:
            return {
                "slot_open_ms": key[0],
                "symbol": key[1],
                "economic_status": None if er is None else er.get("status"),
                "execution_status": None if xr is None else xr.get("status"),
                "reason": "asymmetric_attempt_presence",
            }
        e_u = float(er.get("executed_units", 0.0) or 0.0)
        x_u = float(xr.get("executed_units", 0.0) or 0.0)
        if er.get("status") != xr.get("status") or abs(e_u - x_u) > 1e-12:
            return {
                "slot_open_ms": key[0],
                "symbol": key[1],
                "intent_id": er.get("intent_id"),
                "economic_status": er.get("status"),
                "execution_status": xr.get("status"),
                "economic_units": e_u,
                "execution_units": x_u,
                "execution_reason": xr.get("reason"),
            }
    return None


def run_dual_account_replay(
    *,
    run_id: str,
    initial_capital_usdt: float,
    authorized_start_ms: int,
    authorized_end_ms: int,
    raw_5m_perp_by_symbol: Mapping[str, pd.DataFrame],
    raw_5m_mark_by_symbol: Mapping[str, pd.DataFrame],
    funding_by_symbol: Mapping[str, FundingLedgerV2],
    decide: DecisionFn,
    safety_decide: SafetyDecisionFn | None = None,
    model_ref: ModelRef | None = None,
    venue_registry: VenueStatusRegistry | None = None,
    rule_schedule: MarketRuleSchedule | None = None,
    margin_schedules: Mapping[str, SymbolMarginSchedule] | None = None,
    pit_status_by_symbol: Mapping[str, pd.DataFrame] | None = None,
    prepared_tape: PreparedMarketTape | None = None,
    decision_timestamps_ms: Sequence[int] | None = None,
    cost_bp_per_side: float = DEFAULT_COST_BP_PER_SIDE,
    close_reserve_bp: float | None = None,
    adverse_funding_mult: float = 1.0,
    funding_boundary_shift_ms: int = 0,
    decision_clock_ms: int = HOUR_MS,
    require_terminal_flat: bool = True,
    allow_approximate_filters: bool = True,
    data_digest: str = "",
) -> DualAccountReplayResult:
    """Run matched-capital Economic (continuous) and Execution (grid) accounts independently."""
    common_kw: dict[str, Any] = {
        "prepared_tape": prepared_tape
        or prepare_market_tape(
            raw_5m_perp_by_symbol=raw_5m_perp_by_symbol,
            raw_5m_mark_by_symbol=raw_5m_mark_by_symbol,
        ),
        "raw_5m_perp_by_symbol": raw_5m_perp_by_symbol,
        "raw_5m_mark_by_symbol": raw_5m_mark_by_symbol,
        "funding_by_symbol": funding_by_symbol,
        "decide": decide,
        "safety_decide": safety_decide,
        "model_ref": model_ref,
        "venue_registry": venue_registry,
        "rule_schedule": rule_schedule,
        "margin_schedules": margin_schedules,
        "pit_status_by_symbol": pit_status_by_symbol,
        "decision_timestamps_ms": decision_timestamps_ms,
    }
    econ_cfg = V2ReplayConfig(
        run_id=run_id,
        account_id=f"{run_id}:ECONOMIC:{initial_capital_usdt:g}",
        account_mode="ECONOMIC",
        initial_capital_usdt=initial_capital_usdt,
        authorized_start_ms=authorized_start_ms,
        authorized_end_ms=authorized_end_ms,
        cost_bp_per_side=cost_bp_per_side,
        close_reserve_bp=close_reserve_bp,
        adverse_funding_mult=adverse_funding_mult,
        funding_boundary_shift_ms=funding_boundary_shift_ms,
        decision_clock_ms=decision_clock_ms,
        require_terminal_flat=require_terminal_flat,
        allow_approximate_filters=allow_approximate_filters,
        data_digest=data_digest,
    )
    exec_cfg = V2ReplayConfig(
        run_id=run_id,
        account_id=f"{run_id}:EXECUTION:{initial_capital_usdt:g}",
        account_mode="EXECUTION",
        initial_capital_usdt=initial_capital_usdt,
        authorized_start_ms=authorized_start_ms,
        authorized_end_ms=authorized_end_ms,
        cost_bp_per_side=cost_bp_per_side,
        close_reserve_bp=close_reserve_bp,
        adverse_funding_mult=adverse_funding_mult,
        funding_boundary_shift_ms=funding_boundary_shift_ms,
        decision_clock_ms=decision_clock_ms,
        require_terminal_flat=require_terminal_flat,
        allow_approximate_filters=allow_approximate_filters,
        data_digest=data_digest,
    )
    econ_res = simulate_v2_replay(econ_cfg, **common_kw)
    exec_res = simulate_v2_replay(exec_cfg, **common_kw)
    first_div = _find_first_divergence(econ_res, exec_res)
    delta_usdt = float(exec_res.summary["net_pnl_usdt"] - econ_res.summary["net_pnl_usdt"])
    return DualAccountReplayResult(
        initial_capital_usdt=float(initial_capital_usdt),
        economic=econ_res,
        execution=exec_res,
        first_divergent_state=first_div,
        comparison={
            "economic_net_usdt": econ_res.summary["net_pnl_usdt"],
            "execution_net_usdt": exec_res.summary["net_pnl_usdt"],
            "execution_minus_economic_usdt": delta_usdt,
            "execution_minus_economic_pts": float(100.0 * delta_usdt / initial_capital_usdt),
            "economic_verdict": econ_res.verdict,
            "execution_verdict": exec_res.verdict,
        },
    )


def run_attribution_bridge_replay(
    *,
    run_id: str,
    initial_capital_usdt: float,
    authorized_start_ms: int,
    authorized_end_ms: int,
    raw_5m_perp_by_symbol: Mapping[str, pd.DataFrame],
    raw_5m_mark_by_symbol: Mapping[str, pd.DataFrame],
    funding_by_symbol: Mapping[str, FundingLedgerV2],
    decide: DecisionFn,
    safety_decide: SafetyDecisionFn | None = None,
    model_ref: ModelRef | None = None,
    venue_registry: VenueStatusRegistry | None = None,
    rule_schedule: MarketRuleSchedule | None = None,
    margin_schedules: Mapping[str, SymbolMarginSchedule] | None = None,
    pit_status_by_symbol: Mapping[str, pd.DataFrame] | None = None,
    prepared_tape: PreparedMarketTape | None = None,
    decision_timestamps_ms: Sequence[int] | None = None,
    cost_bp_per_side: float = DEFAULT_COST_BP_PER_SIDE,
    close_reserve_bp: float | None = None,
    adverse_funding_mult: float = 1.0,
    funding_boundary_shift_ms: int = 0,
    decision_clock_ms: int = HOUR_MS,
    require_terminal_flat: bool = True,
    allow_approximate_filters: bool = True,
    data_digest: str = "",
) -> AttributionBridgeResult:
    """Replay E, G, O, X arms and attribute X-E = (O-E) omissions + (G-O) rounding + (X-G) feedback."""
    common_kw: dict[str, Any] = {
        "prepared_tape": prepared_tape
        or prepare_market_tape(
            raw_5m_perp_by_symbol=raw_5m_perp_by_symbol,
            raw_5m_mark_by_symbol=raw_5m_mark_by_symbol,
        ),
        "raw_5m_perp_by_symbol": raw_5m_perp_by_symbol,
        "raw_5m_mark_by_symbol": raw_5m_mark_by_symbol,
        "funding_by_symbol": funding_by_symbol,
        "decide": decide,
        "safety_decide": safety_decide,
        "model_ref": model_ref,
        "venue_registry": venue_registry,
        "rule_schedule": rule_schedule,
        "margin_schedules": margin_schedules,
        "pit_status_by_symbol": pit_status_by_symbol,
        "decision_timestamps_ms": decision_timestamps_ms,
    }

    def _cfg(label: str, mode: AccountMode) -> V2ReplayConfig:
        return V2ReplayConfig(
            run_id=run_id,
            account_id=f"{run_id}:{label}:{initial_capital_usdt:g}",
            account_mode=mode,
            initial_capital_usdt=initial_capital_usdt,
            authorized_start_ms=authorized_start_ms,
            authorized_end_ms=authorized_end_ms,
            cost_bp_per_side=cost_bp_per_side,
            close_reserve_bp=close_reserve_bp,
            adverse_funding_mult=adverse_funding_mult,
            funding_boundary_shift_ms=funding_boundary_shift_ms,
            decision_clock_ms=decision_clock_ms,
            require_terminal_flat=require_terminal_flat,
            allow_approximate_filters=allow_approximate_filters,
            data_digest=data_digest,
        )

    # E: Live continuous Economic account -> captures frozen intent tape.
    arm_e = simulate_v2_replay(_cfg("E", "ECONOMIC"), **common_kw)
    # G: Grid projection on E's frozen intent tape -> captures omission mask.
    arm_g = simulate_v2_replay(
        _cfg("G", "EXECUTION"),
        tape_replay_actions=arm_e.frozen_intent_tape,
        **common_kw,
    )
    # O: Continuous sizes on E's frozen intent tape with G's omission mask.
    arm_o = simulate_v2_replay(
        _cfg("O", "ECONOMIC"),
        tape_replay_actions=arm_e.frozen_intent_tape,
        omitted_cohorts_mask=arm_g.omitted_cohorts,
        **common_kw,
    )
    # X: Live stateful Execution grid account.
    arm_x = simulate_v2_replay(_cfg("X", "EXECUTION"), **common_kw)

    e_net = float(arm_e.summary["net_pnl_usdt"])
    g_net = float(arm_g.summary["net_pnl_usdt"])
    o_net = float(arm_o.summary["net_pnl_usdt"])
    x_net = float(arm_x.summary["net_pnl_usdt"])

    omission_u = o_net - e_net
    rounding_u = g_net - o_net
    feedback_u = x_net - g_net
    total_u = x_net - e_net
    rec_err = abs((omission_u + rounding_u + feedback_u) - total_u)

    # Separate avoided losses vs missed winners on omitted cohorts from E's realized episodes.
    avoided_losses = 0.0
    missed_winners = 0.0
    if not arm_e.episodes.empty and arm_g.omitted_cohorts:
        om_eps = arm_e.episodes.loc[arm_e.episodes["cohort_id"].isin(arm_g.omitted_cohorts)]
        for pnl_val in om_eps["net_pnl_usdt"].tolist():
            pv = float(pnl_val)
            if pv < 0.0:
                avoided_losses += -pv
            elif pv > 0.0:
                missed_winners += pv

    def _exogenous_intent_trace(res: V2ReplayResult) -> list[tuple[int, int, str, float, str]]:
        if res.intents.empty:
            return []
        cols = ["decision_ms", "release_ms", "symbol", "target_units", "role"]
        return [
            (int(r[0]), int(r[1]), str(r[2]), round(float(r[3]), 12), str(r[4]))
            for r in res.intents[cols].itertuples(index=False, name=None)
        ]

    exogenous_equal = _exogenous_intent_trace(arm_e) == _exogenous_intent_trace(arm_x)
    feedback_consistent = (not exogenous_equal) or (abs(feedback_u) <= V2_LEDGER_TOLERANCE_USDT)

    bridge_ok = (
        arm_e.replay_valid
        and arm_g.replay_valid
        and arm_o.replay_valid
        and arm_x.replay_valid
        and rec_err <= V2_LEDGER_TOLERANCE_USDT
        and feedback_consistent
    )
    attr_status: Literal["RESOLVED", "UNRESOLVED_COMBINED_RESIDUAL"] = (
        "RESOLVED" if bridge_ok else "UNRESOLVED_COMBINED_RESIDUAL"
    )
    cap = float(initial_capital_usdt)
    return AttributionBridgeResult(
        initial_capital_usdt=cap,
        attribution_status=attr_status,
        arm_E=arm_e,
        arm_G=arm_g,
        arm_O=arm_o,
        arm_X=arm_x,
        omission_usdt=float(omission_u),
        rounding_usdt=float(rounding_u),
        state_feedback_usdt=float(feedback_u),
        total_usdt=float(total_u),
        omission_pts=float(100.0 * omission_u / cap),
        rounding_pts=float(100.0 * rounding_u / cap),
        state_feedback_pts=float(100.0 * feedback_u / cap),
        total_pts=float(100.0 * total_u / cap),
        avoided_losses_usdt=float(avoided_losses),
        missed_winners_usdt=float(missed_winners),
        reconcile_error_usdt=float(rec_err),
        omitted_cohorts=tuple(sorted(arm_g.omitted_cohorts)),
    )


__all__ = [
    "_find_first_divergence",
    "run_attribution_bridge_replay",
    "run_dual_account_replay",
    "simulate_v2_replay",
]
