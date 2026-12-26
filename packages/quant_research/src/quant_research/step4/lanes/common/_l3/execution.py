"""V2 replay decision invocation, frozen tape expansion, intent netting, filters, and fill execution."""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Any, Literal

from .....studio.engine.ledger import _evaluate_portfolio_risk_state, _mark_bar_valid_extrema
from ....universe import evaluate_slot_execution_validity
from .filters import _to_dec, first_slot_strictly_after, quantize_target, target_filter
from .ledger import _V2ReplayContext
from .models import TapeActionRecord, TargetOrderIntent


def invoke_decisions(ctx: _V2ReplayContext, decision_ms: int) -> None:
    """Invoke safety and alpha callbacks causally at decision_ms and queue scheduled intents."""
    if ctx.tape_replay_actions is not None or int(decision_ms) < ctx.auth_start:
        return
    asof_view, filled_state = ctx.build_asof_and_state(decision_ms)
    emitted: list[TargetOrderIntent] = []

    # Safety callback runs unconditionally first (never blocked by model or optional features).
    if ctx.safety_decide is not None:
        emitted.extend(ctx.safety_decide(asof_view, filled_state))

    # Validate optional model timing before allowing risk-increasing Alpha intents.
    model_ok = True
    model_reasons: tuple[str, ...] = ()
    if ctx.model_ref is not None:
        model_ok, model_reasons = ctx.model_ref.validate_at_decision(decision_ms)
        if not model_ok:
            for mr in model_reasons:
                ctx.record_violation(decision_ms, "*", "MODEL_TIMING_VIOLATION", mr)

    if ctx.retry_clock:
        alpha = ctx.decide(asof_view, filled_state, ctx.model_ref, retry_symbols=ctx.retry_symbols)
    else:
        alpha = ctx.decide(asof_view, filled_state, ctx.model_ref)
    for a_int in alpha:
        if int(a_int.decision_ms) != int(decision_ms):
            ctx.record_violation(
                decision_ms,
                a_int.symbol,
                "INTENT_DECISION_MS_MISMATCH",
                f"intent.decision_ms={a_int.decision_ms} != {decision_ms}",
            )
            continue
        cur_q = ctx.positions[a_int.symbol].qty
        is_risk_inc = abs(a_int.target_units) > abs(cur_q) + 1e-12 or (
            abs(cur_q) > 1e-12
            and abs(a_int.target_units) > 1e-12
            and math.copysign(1.0, a_int.target_units) != math.copysign(1.0, cur_q)
        )
        if not model_ok and is_risk_inc:
            ctx.rejection_rows.append(
                {
                    "run_id": ctx.config.run_id,
                    "account_id": ctx.config.account_id,
                    "intent_id": a_int.intent_id,
                    "group_id": a_int.group_id,
                    "symbol": a_int.symbol,
                    "timestamp_ms": decision_ms,
                    "stage": "model_gate",
                    "reasons": ",".join(model_reasons),
                }
            )
            continue
        emitted.append(a_int)

    for it in emitted:
        ref_px = (
            it.reference_price
            if it.reference_price is not None
            else asof_view.reference_prices.get(it.symbol)
        )
        sched_slot = first_slot_strictly_after(it.release_ms)
        enriched = TargetOrderIntent(
            intent_id=it.intent_id,
            group_id=it.group_id,
            symbol=it.symbol,
            target_units=float(it.target_units),
            decision_ms=int(it.decision_ms),
            release_ms=int(it.release_ms),
            expiry_ms=it.expiry_ms,
            reason=it.reason,
            role=it.role,
            sleeve=it.sleeve,
            cohort_id=it.cohort_id,
            reduction_fraction=it.reduction_fraction,
            reference_price=ref_px,
            initial_risk_usdt=it.initial_risk_usdt,
            priority=float(it.priority),
            supersedes_intent_id=it.supersedes_intent_id,
        )
        # Honor cross-slot and same-slot explicit supersession immediately on admission.
        if enriched.supersedes_intent_id is not None:
            kept_pending: list[tuple[int, TargetOrderIntent]] = []
            for prev_slot, prev_it in ctx.pending_intents:
                if prev_it.intent_id == enriched.supersedes_intent_id:
                    if prev_it.symbol != enriched.symbol:
                        ctx.record_violation(
                            decision_ms,
                            enriched.symbol,
                            "SUPERSESSION_SYMBOL_MISMATCH",
                            f"Intent {enriched.intent_id} ({enriched.symbol}) cannot supersede "
                            f"{prev_it.intent_id} ({prev_it.symbol})",
                        )
                        kept_pending.append((prev_slot, prev_it))
                    else:
                        ctx.attempt_rows.append(
                            {
                                "run_id": ctx.config.run_id,
                                "account_id": ctx.config.account_id,
                                "intent_id": prev_it.intent_id,
                                "group_id": prev_it.group_id,
                                "symbol": prev_it.symbol,
                                "slot_open_ms": prev_slot,
                                "superseded_by_intent_id": enriched.intent_id,
                                "superseded_at_ms": int(decision_ms),
                                "status": "superseded",
                                "reason": f"superseded_by:{enriched.intent_id}",
                            }
                        )
                else:
                    kept_pending.append((prev_slot, prev_it))
            ctx.pending_intents = kept_pending

        ctx.pending_intents.append((sched_slot, enriched))
        ctx.intent_rows.append(
            {
                "run_id": ctx.config.run_id,
                "account_id": ctx.config.account_id,
                "intent_id": enriched.intent_id,
                "group_id": enriched.group_id,
                "symbol": enriched.symbol,
                "sleeve": enriched.sleeve,
                "role": enriched.role,
                "decision_ms": enriched.decision_ms,
                "release_ms": enriched.release_ms,
                "scheduled_slot_open_ms": sched_slot,
                "expiry_ms": enriched.expiry_ms,
                "target_units": enriched.target_units,
                "reference_price": enriched.reference_price,
                "reason": enriched.reason,
            }
        )


def _expand_tape_actions_for_slot(
    ctx: _V2ReplayContext, t_slot: int, due_intents: list[TargetOrderIntent]
) -> None:
    """Convert frozen tape actions into due intents when replaying G or O arms."""
    due_tape = ctx.tape_by_slot.get(t_slot, [])
    for tact in due_tape:
        pos = ctx.positions[tact.symbol]
        if tact.tape_kind == "open_cohort":
            if tact.cohort_id in ctx.omit_mask:
                ctx.omitted_cohorts_local.add(tact.cohort_id)
                ctx.attempt_rows.append(
                    {
                        "run_id": ctx.config.run_id,
                        "account_id": ctx.config.account_id,
                        "intent_id": tact.intent_id,
                        "group_id": tact.group_id,
                        "symbol": tact.symbol,
                        "slot_open_ms": t_slot,
                        "status": "skipped",
                        "reason": "omission_mask_applied",
                    }
                )
                continue
            target_u = tact.target_units
            eff_cohort = tact.cohort_id
        elif tact.tape_kind == "add_cohort":
            if (
                tact.cohort_id in ctx.omitted_cohorts_local
                or abs(pos.qty) <= 1e-12
                or (pos.cohort_id is not None and pos.cohort_id != tact.cohort_id)
            ):
                ctx.attempt_rows.append(
                    {
                        "run_id": ctx.config.run_id,
                        "account_id": ctx.config.account_id,
                        "intent_id": tact.intent_id,
                        "group_id": tact.group_id,
                        "symbol": tact.symbol,
                        "slot_open_ms": t_slot,
                        "status": "skipped",
                        "reason": "omitted_cohort_no_orphan_add",
                    }
                )
                continue
            # Replay the exact committed absolute signed target from the frozen tape (not pos + delta).
            target_u = tact.target_units
            eff_cohort = tact.cohort_id
        elif tact.tape_kind in ("trim_cohort", "close_cohort"):
            if (
                tact.cohort_id in ctx.omitted_cohorts_local
                or abs(pos.qty) <= 1e-12
                or (pos.cohort_id is not None and pos.cohort_id != tact.cohort_id)
            ):
                ctx.attempt_rows.append(
                    {
                        "run_id": ctx.config.run_id,
                        "account_id": ctx.config.account_id,
                        "intent_id": tact.intent_id,
                        "group_id": tact.group_id,
                        "symbol": tact.symbol,
                        "slot_open_ms": t_slot,
                        "status": "skipped",
                        "reason": "omitted_cohort_no_orphan_exit",
                    }
                )
                continue
            frac = 1.0 if tact.tape_kind == "close_cohort" else float(tact.reduction_fraction or 0.0)
            target_u = 0.0 if frac >= 1.0 else pos.qty * (1.0 - frac)
            eff_cohort = tact.cohort_id
        else:
            # flip_cohort: close existing cohort if held, open new cohort unless omitted.
            if tact.cohort_id in ctx.omit_mask:
                ctx.omitted_cohorts_local.add(tact.cohort_id)
                if abs(pos.qty) <= 1e-12 or (
                    tact.close_cohort_id is not None
                    and pos.cohort_id is not None
                    and pos.cohort_id != tact.close_cohort_id
                ):
                    continue
                target_u = 0.0
                eff_cohort = tact.close_cohort_id or tact.cohort_id
            else:
                target_u = tact.target_units
                eff_cohort = tact.cohort_id

        due_intents.append(
            TargetOrderIntent(
                intent_id=tact.intent_id,
                group_id=tact.group_id,
                symbol=tact.symbol,
                target_units=float(target_u),
                decision_ms=tact.decision_ms,
                release_ms=tact.release_ms,
                expiry_ms=tact.expiry_ms,
                reason=tact.reason,
                role=tact.role,
                sleeve=tact.sleeve,
                cohort_id=eff_cohort,
                reduction_fraction=tact.reduction_fraction,
                reference_price=tact.reference_price,
                initial_risk_usdt=tact.initial_risk_usdt,
                priority=tact.priority,
            )
        )


def execute_slot_intents(ctx: _V2ReplayContext, t_slot: int) -> list[dict[str, Any]]:
    """Phase 4: Expire stale intents, net due intents, check filters/margin/guards, and apply fills."""
    config = ctx.config
    symbols = ctx.symbols
    positions = ctx.positions

    # 4a) Expire stale intents.
    still_pending: list[tuple[int, TargetOrderIntent]] = []
    due_intents: list[TargetOrderIntent] = []
    for s_open, it in ctx.pending_intents:
        if it.expiry_ms is not None and s_open > int(it.expiry_ms):
            ctx.attempt_rows.append(
                {
                    "run_id": config.run_id,
                    "account_id": config.account_id,
                    "intent_id": it.intent_id,
                    "group_id": it.group_id,
                    "symbol": it.symbol,
                    "slot_open_ms": s_open,
                    "status": "expired",
                    "reason": "intent_expired_before_slot",
                }
            )
            continue
        if s_open == t_slot:
            due_intents.append(it)
        elif s_open > t_slot:
            still_pending.append((s_open, it))
        else:
            # Past-due intent that missed its scheduled slot cannot retry later.
            ctx.attempt_rows.append(
                {
                    "run_id": config.run_id,
                    "account_id": config.account_id,
                    "intent_id": it.intent_id,
                    "group_id": it.group_id,
                    "symbol": it.symbol,
                    "slot_open_ms": s_open,
                    "status": "rejected",
                    "reason": "missed_scheduled_slot_no_retry",
                }
            )
    ctx.pending_intents = still_pending

    # 4b) Convert frozen tape actions into due intents when replaying G or O arms.
    _expand_tape_actions_for_slot(ctx, t_slot, due_intents)

    # Group due intents by symbol, apply safety priority and deterministic netting.
    by_sym_intents: dict[str, list[TargetOrderIntent]] = {}
    for it in due_intents:
        by_sym_intents.setdefault(it.symbol, []).append(it)

    slot_fills_applied: list[dict[str, Any]] = []
    group_outcomes: dict[str, list[tuple[str, bool]]] = {}

    for sym in sorted(by_sym_intents.keys()):
        sym_intents = by_sym_intents[sym]
        pos = positions[sym]
        safety_its = [x for x in sym_intents if x.role == "safety"]
        if safety_its:
            # Safety unconditionally overrides Alpha intents on the same symbol/slot.
            safety_its.sort(key=lambda x: (-x.decision_ms, -x.priority, x.intent_id))
            active_set = [safety_its[0]]
            for dropped in [x for x in sym_intents if x.intent_id != safety_its[0].intent_id]:
                ctx.attempt_rows.append(
                    {
                        "run_id": config.run_id,
                        "account_id": config.account_id,
                        "intent_id": dropped.intent_id,
                        "group_id": dropped.group_id,
                        "symbol": sym,
                        "slot_open_ms": t_slot,
                        "status": "overridden_by_safety",
                        "reason": f"overridden_by:{safety_its[0].intent_id}",
                    }
                )
        else:
            # Resolve per-sleeve latest intent deterministically, then net across sleeves.
            by_sleeve: dict[str, TargetOrderIntent] = {}
            for x in sorted(sym_intents, key=lambda i: (i.decision_ms, i.priority, i.intent_id)):
                if x.sleeve in by_sleeve:
                    prev_it = by_sleeve[x.sleeve]
                    ctx.attempt_rows.append(
                        {
                            "run_id": config.run_id,
                            "account_id": config.account_id,
                            "intent_id": prev_it.intent_id,
                            "group_id": prev_it.group_id,
                            "symbol": sym,
                            "slot_open_ms": t_slot,
                            "status": "superseded",
                            "reason": f"superseded_by:{x.intent_id}",
                        }
                    )
                by_sleeve[x.sleeve] = x
            active_set = list(by_sleeve.values())

        primary = active_set[0]
        raw_target = float(sum(x.target_units for x in active_set))
        eff_role = primary.role
        eff_group = primary.group_id
        eff_intent_id = primary.intent_id
        eff_dec_ms = max(x.decision_ms for x in active_set)
        eff_rel_ms = max(x.release_ms for x in active_set)
        ref_px = primary.reference_price or ctx.latest_known_close(sym, eff_dec_ms)
        eff_cohort = primary.cohort_id

        # Record frozen tape action when running live (not tape-replay mode).
        if ctx.tape_replay_actions is None:
            ctx.tape_seq += 1
            q_b = pos.qty
            if abs(q_b) <= 1e-12 and abs(raw_target) > 1e-12:
                if eff_cohort is None:
                    ctx.cohort_seq += 1
                    eff_cohort = f"C:{sym}:{ctx.cohort_seq}"
                t_kind: Literal[
                    "open_cohort", "add_cohort", "trim_cohort", "close_cohort", "flip_cohort"
                ] = "open_cohort"
                red_f = None
                close_cid = None
            elif abs(q_b) > 1e-12 and abs(raw_target) <= 1e-12:
                t_kind = "close_cohort"
                eff_cohort = pos.cohort_id or eff_cohort or f"C:{sym}:close:{ctx.tape_seq}"
                red_f = 1.0
                close_cid = eff_cohort
            elif abs(q_b) > 1e-12 and math.copysign(1.0, raw_target) == math.copysign(1.0, q_b):
                eff_cohort = pos.cohort_id or eff_cohort or f"C:{sym}:mod:{ctx.tape_seq}"
                if abs(raw_target) >= abs(q_b):
                    t_kind = "add_cohort"
                    red_f = None
                else:
                    t_kind = "trim_cohort"
                    red_f = (
                        float(primary.reduction_fraction)
                        if primary.reduction_fraction is not None
                        else float(1.0 - abs(raw_target) / abs(q_b))
                    )
                close_cid = None
            else:
                close_cid = pos.cohort_id or f"C:{sym}:close:{ctx.tape_seq}"
                if eff_cohort is None or eff_cohort == close_cid:
                    ctx.cohort_seq += 1
                    eff_cohort = f"C:{sym}:{ctx.cohort_seq}"
                t_kind = "flip_cohort"
                red_f = 1.0
            if abs(raw_target - q_b) > 1e-12:
                ctx.tape_records.append(
                    TapeActionRecord(
                        tape_seq=ctx.tape_seq,
                        intent_id=eff_intent_id,
                        group_id=eff_group,
                        symbol=sym,
                        decision_ms=eff_dec_ms,
                        release_ms=eff_rel_ms,
                        expiry_ms=primary.expiry_ms,
                        role=eff_role,
                        sleeve=primary.sleeve,
                        reason=primary.reason,
                        tape_kind=t_kind,
                        cohort_id=eff_cohort or f"C:{sym}:{ctx.tape_seq}",
                        close_cohort_id=close_cid,
                        target_units=raw_target,
                        delta_units=float(raw_target - q_b),
                        reduction_fraction=red_f,
                        reference_price=ref_px,
                        initial_risk_usdt=primary.initial_risk_usdt,
                        priority=primary.priority,
                    )
                )

        raw_delta = raw_target - pos.qty
        if abs(raw_delta) <= 1e-12:
            ctx.attempt_rows.append(
                {
                    "run_id": config.run_id,
                    "account_id": config.account_id,
                    "intent_id": eff_intent_id,
                    "group_id": eff_group,
                    "symbol": sym,
                    "slot_open_ms": t_slot,
                    "raw_target_units": raw_target,
                    "rounded_target_units": raw_target,
                    "delta_units": 0.0,
                    "status": "noop",
                    "reason": "already_at_target",
                }
            )
            continue

        # Grid rounding & market filter validation (EXECUTION mode vs ECONOMIC mode).
        rule_source = "ECONOMIC_CONTINUOUS"
        rule_hash = "none"
        dust_adjusted = False
        if config.account_mode == "ECONOMIC":
            rounded_target = float(raw_target)
            exec_delta = float(raw_delta)
            mult = ctx.r_sched.multiplier_for(sym, t_slot)
        else:
            rule = ctx.r_sched.rule_at(sym, t_slot, asof_ms=eff_dec_ms)
            if rule is None:
                ctx.exec_verif_status = "UNVERIFIED_EXECUTION"
                ctx.record_violation(
                    t_slot,
                    sym,
                    "UNVERIFIED_EXECUTION_MISSING_RULE",
                    f"No published MarketFilterRule for {sym} at {t_slot} (no silent generic fallback)",
                )
                ctx.rejection_rows.append(
                    {
                        "run_id": config.run_id,
                        "account_id": config.account_id,
                        "intent_id": eff_intent_id,
                        "group_id": eff_group,
                        "symbol": sym,
                        "timestamp_ms": t_slot,
                        "stage": "market_filter",
                        "reasons": "missing_market_filter_rule",
                    }
                )
                group_outcomes.setdefault(eff_group, []).append((sym, False))
                continue
            if rule.precision_status == "APPROXIMATE_SCENARIO":
                if not config.allow_approximate_filters:
                    ctx.exec_verif_status = "UNVERIFIED_EXECUTION"
                    ctx.record_violation(
                        t_slot,
                        sym,
                        "UNVERIFIED_EXECUTION_APPROXIMATE_FORBIDDEN",
                        f"Approximate filter rejected for {sym}",
                    )
                    continue
                if ctx.exec_verif_status == "EXACT_HISTORICAL":
                    ctx.exec_verif_status = "APPROXIMATE_SCENARIO"
            rule_source = rule.rule_source
            rule_hash = rule.rule_hash
            mult = float(rule.contract_multiplier)

            d_cur = _to_dec(f"{pos.qty:.12f}")
            d_raw_tgt = _to_dec(f"{raw_target:.12f}")
            d_rnd_tgt, d_ref, dust = quantize_target(
                d_cur, d_raw_tgt, ref_px or pos.avg_entry_price or 0.0, rule
            )
            if dust:
                if rule.dust_policy == "close_residual_to_zero":
                    d_rnd_tgt = Decimal("0")
                    dust_adjusted = True
                else:
                    ctx.attempt_rows.append(
                        {
                            "run_id": config.run_id,
                            "account_id": config.account_id,
                            "intent_id": eff_intent_id,
                            "group_id": eff_group,
                            "symbol": sym,
                            "slot_open_ms": t_slot,
                            "raw_target_units": raw_target,
                            "rounded_target_units": float(d_rnd_tgt),
                            "skipped_units": float(d_rnd_tgt - d_cur),
                            "executed_units": 0.0,
                            "held_units": float(pos.qty),
                            "rule_source": rule_source,
                            "rule_hash": rule_hash,
                            "status": "skipped",
                            "reason": "dust_residual_below_minimum",
                        }
                    )
                    group_outcomes.setdefault(eff_group, []).append((sym, False))
                    continue

            d_delta = d_rnd_tgt - d_cur
            skip_reason = target_filter(d_cur, d_rnd_tgt, d_ref, rule)

            if skip_reason is not None:
                # Legal pre-trade filter skip (does NOT invalidate replay; track omitted cohort!).
                if eff_cohort is not None and abs(pos.qty) <= 1e-12:
                    ctx.omitted_cohorts_local.add(eff_cohort)
                ctx.attempt_rows.append(
                    {
                        "run_id": config.run_id,
                        "account_id": config.account_id,
                        "intent_id": eff_intent_id,
                        "group_id": eff_group,
                        "symbol": sym,
                        "slot_open_ms": t_slot,
                        "raw_target_units": raw_target,
                        "rounded_target_units": float(d_rnd_tgt),
                        "skipped_units": float(raw_delta),
                        "executed_units": 0.0,
                        "held_units": float(pos.qty),
                        "rule_source": rule_source,
                        "rule_hash": rule_hash,
                        "status": "skipped",
                        "reason": skip_reason,
                    }
                )
                group_outcomes.setdefault(eff_group, []).append((sym, False))
                continue

            rounded_target = float(d_rnd_tgt)
            exec_delta = float(d_delta)

        pos.multiplier = mult

        # Classify execution action and physical exposure change INDEPENDENTLY of role labels!
        cur_abs = abs(pos.qty)
        tgt_abs = abs(rounded_target)
        is_flip = (
            cur_abs > 1e-12
            and tgt_abs > 1e-12
            and math.copysign(1.0, rounded_target) != math.copysign(1.0, pos.qty)
        )
        if eff_role == "safety":
            action_kind = "safety"
        elif eff_role == "terminal":
            action_kind = "terminal"
        elif is_flip:
            action_kind = "reverse_open"
        elif cur_abs <= 1e-12:
            action_kind = "enter"
        elif tgt_abs <= 1e-12:
            action_kind = "exit"
        elif tgt_abs > cur_abs:
            action_kind = "add"
        else:
            action_kind = "trim"

        # Exposure-based risk increase: fresh opens, same-side adds, and ALL flips (both sides),
        # never bypassed by role="safety" or role="terminal". Pure reductions remain unblocked.
        risk_increasing = (
            (cur_abs <= 1e-12 and tgt_abs > 1e-12)
            or (not is_flip and tgt_abs > cur_abs + 1e-12)
            or is_flip
        )
        if risk_increasing and sym in ctx.valid_m_scheds:
            if not ctx.valid_m_scheds[sym].is_effective_at(t_slot):
                ctx.safety_unverified = True
                ctx.record_violation(
                    t_slot,
                    sym,
                    "EXPIRED_MARGIN_SCHEDULE",
                    f"SymbolMarginSchedule for {sym} not effective at {t_slot}",
                )
            else:
                # Causal pre-trade reference ONLY (never falls back to raw accounting mark or future bar!).
                # If no causal reference exists yet (e.g. t=0), actual execution margin recheck below enforces IM.
                px_chk = (
                    ref_px
                    or ctx.latest_known_mark_close(sym, eff_dec_ms)
                    or (pos.last_fill_price if pos.last_fill_price > 0.0 else None)
                    or (pos.avg_entry_price if pos.avg_entry_price > 0.0 else None)
                )
                if px_chk is not None and px_chk > 0.0:
                    hyp_qtys = {s: positions[s].qty for s in symbols}
                    hyp_avgs = {s: positions[s].avg_entry_price for s in symbols}
                    hyp_mults = {s: positions[s].multiplier for s in symbols}
                    hyp_px = {
                        s: (
                            ctx.causal_released_mark_for_position(s, positions[s], eff_dec_ms)
                            if abs(positions[s].qty) > 1e-12
                            else px_chk
                        )
                        for s in symbols
                    }
                    hyp_px[sym] = px_chk
                    usable_c = min(
                        ctx.policy_visible_cash_at(eff_dec_ms),
                        float(ctx.cash_usdt - ctx.unreleased_positive_credits_at(eff_dec_ms)),
                    )
                    est_fee = abs(exec_delta) * mult * px_chk * ctx.cost_rate
                    hyp_realized = 0.0
                    if abs(pos.qty) <= 1e-12:
                        hyp_avgs[sym] = px_chk
                    elif is_flip:
                        hyp_realized = pos.qty * mult * (px_chk - pos.avg_entry_price)
                        hyp_avgs[sym] = px_chk
                    else:
                        hyp_avgs[sym] = (
                            abs(pos.qty) * pos.avg_entry_price + abs(exec_delta) * px_chk
                        ) / abs(rounded_target)
                    hyp_qtys[sym] = rounded_target
                    hyp_eval = _evaluate_portfolio_risk_state(
                        state_name="pre_trade_margin_check",
                        qtys=hyp_qtys,
                        avg_entries=hyp_avgs,
                        multipliers=hyp_mults,
                        cash_usdt=usable_c + hyp_realized - est_fee,
                        eval_prices=hyp_px,
                        interval_lows=hyp_px,
                        interval_highs=hyp_px,
                        margin_schedules=ctx.valid_m_scheds,
                        close_reserve_bp=ctx.close_reserve_bp,
                        asof_start_ms=t_slot,
                    )
                    if hyp_eval["equity_usdt"] < hyp_eval["init_margin_usdt"] + hyp_eval["close_reserve_usdt"]:
                        ctx.record_violation(
                            t_slot,
                            sym,
                            "INSUFFICIENT_ENTRY_MARGIN",
                            f"Required IM+reserve={hyp_eval['init_margin_usdt'] + hyp_eval['close_reserve_usdt']:.4f} "
                            f"> usable equity={hyp_eval['equity_usdt']:.4f}",
                        )
                        ctx.rejection_rows.append(
                            {
                                "run_id": config.run_id,
                                "account_id": config.account_id,
                                "intent_id": eff_intent_id,
                                "group_id": eff_group,
                                "symbol": sym,
                                "timestamp_ms": t_slot,
                                "stage": "margin_admission",
                                "reasons": "insufficient_entry_margin",
                            }
                        )
                        if eff_cohort is not None and abs(pos.qty) <= 1e-12:
                            ctx.omitted_cohorts_local.add(eff_cohort)
                        group_outcomes.setdefault(eff_group, []).append((sym, False))
                        continue

        # ONE symmetric physical execution guard for ALL actions (no slot search, no override).
        raw_bar = ctx.perp_idx_by_sym[sym].get(t_slot)
        if raw_bar is not None and bool(raw_bar.get("_is_duplicate", False)):
            raw_bar = None  # duplicate raw 5m bar invalidates the slot
        if ctx._simple_pit:
            pit_dec_ok = pit_rel_ok = pit_slot_ok = True
            pit_dec_reason = pit_rel_reason = pit_slot_reason = "active"
        else:
            pit_dec_ok, pit_dec_reason, _ = ctx.pit_status_at(sym, eff_dec_ms)
            pit_rel_ok, pit_rel_reason, _ = ctx.pit_status_at(sym, eff_rel_ms)
            pit_slot_ok, pit_slot_reason, _ = ctx.pit_status_at(sym, t_slot)
        req_abs_base = abs(exec_delta) * mult
        eff_v_reg = (
            None
            if (
                ctx._is_simple_active_venue
                and ctx._ceilings[sym] is None
                and pos.instrument_id == ctx._default_inst_ids[sym]
            )
            else ctx.v_reg
        )

        # For a flip, evaluate BOTH reverse_close and reverse_open under the same guard;
        # total external base units per slot = |q_pre| + |q_target| = |exec_delta|.
        val_check = evaluate_slot_execution_validity(
            symbol=sym,
            action="reverse_close" if is_flip else action_kind,  # type: ignore[arg-type]
            decision_ms=eff_dec_ms,
            release_ms=eff_rel_ms,
            slot_open_ms=t_slot,
            raw_5m_bar=raw_bar,
            requested_abs_base_units=req_abs_base,
            venue_registry=eff_v_reg,
            expected_instrument_id=pos.instrument_id,
            pit_slot_venue_ok=pit_slot_ok,
            pit_slot_reason=pit_slot_reason,
            pit_decision_venue_ok=pit_dec_ok,
            pit_decision_reason=pit_dec_reason,
            pit_release_venue_ok=pit_rel_ok,
            pit_release_reason=pit_rel_reason,
            max_participation=config.max_account_slot_participation,
        )

        if not val_check.valid:
            ctx.attempt_rows.append(
                {
                    "run_id": config.run_id,
                    "account_id": config.account_id,
                    "intent_id": eff_intent_id,
                    "group_id": eff_group,
                    "symbol": sym,
                    "slot_open_ms": t_slot,
                    "raw_target_units": raw_target,
                    "rounded_target_units": rounded_target,
                    "skipped_units": exec_delta,
                    "executed_units": 0.0,
                    "held_units": float(pos.qty),
                    "rule_source": rule_source,
                    "rule_hash": rule_hash,
                    "status": "rejected",
                    "reason": ",".join(val_check.reasons),
                }
            )
            ctx.rejection_rows.append(
                {
                    "run_id": config.run_id,
                    "account_id": config.account_id,
                    "intent_id": eff_intent_id,
                    "group_id": eff_group,
                    "symbol": sym,
                    "timestamp_ms": t_slot,
                    "stage": "slot_execution_guard",
                    "reasons": ",".join(val_check.reasons),
                }
            )
            # Failed ex-post feasibility, missing slot, dead bar, clock, ceiling, or cap invalidates replay.
            invalidating_reasons = {
                "missing_raw_5m_slot",
                "raw_5m_slot_timestamp_mismatch",
                "invalid_raw_5m_clock",
                "raw_5m_bar_availability_at_or_after_wall",
                "invalid_raw_5m_ohlc",
                "zero_or_invalid_raw_5m_volume",
                "capacity_limit_exceeded",
                "invalid_participation_ceiling",
                "participation_ceiling_exceeds_hard_limit",
                "hard_last_active_ceiling_veto",
            }
            if any(r in invalidating_reasons for r in val_check.reasons):
                if val_check.hard_ceiling_vetoed:
                    ctx.unpriceable_invalid = True
                ctx.record_violation(
                    t_slot,
                    sym,
                    "EXECUTION_GUARD_FAILURE",
                    f"action={action_kind} reasons={','.join(val_check.reasons)}",
                )
            group_outcomes.setdefault(eff_group, []).append((sym, False))
            continue

        # Execute fill at raw 5m perp open (after rechecking actual execution margin on gaps!).
        assert val_check.executable_price is not None
        fill_px = float(val_check.executable_price)

        if risk_increasing and sym in ctx.valid_m_scheds and ctx.valid_m_scheds[sym].is_effective_at(t_slot):
            act_qtys = {s: positions[s].qty for s in symbols}
            act_avgs = {s: positions[s].avg_entry_price for s in symbols}
            act_mults = {s: positions[s].multiplier for s in symbols}
            act_px: dict[str, float] = {}
            for s in symbols:
                if s == sym:
                    act_px[s] = fill_px
                else:
                    m_idx = ctx.mark_idx_by_sym[s]
                    ohlc = m_idx.mark_ohlc_if_valid(t_slot) if hasattr(m_idx, "mark_ohlc_if_valid") else None
                    if ohlc is None and not hasattr(m_idx, "mark_ohlc_if_valid"):
                        mb = m_idx.get(t_slot)
                        if _mark_bar_valid_extrema(mb):
                            assert mb is not None
                            ohlc = (float(mb["open"]),)
                    if ohlc is not None:
                        act_px[s] = ohlc[0]
                    else:
                        act_px[s] = (
                            ctx.latest_known_mark_close(s, eff_dec_ms)
                            or (positions[s].last_accounting_mark if positions[s].last_accounting_mark > 0.0 else None)
                            or positions[s].avg_entry_price
                            or fill_px
                        )
            exec_usable_c = min(
                ctx.policy_visible_cash_at(eff_dec_ms),
                float(ctx.cash_usdt - ctx.unreleased_positive_credits_at(eff_dec_ms)),
            )
            act_fee = abs(exec_delta) * mult * fill_px * ctx.cost_rate
            act_realized = 0.0
            inter_fail = False
            if abs(pos.qty) <= 1e-12:
                act_avgs[sym] = fill_px
            elif is_flip:
                act_realized = pos.qty * mult * (fill_px - pos.avg_entry_price)
                close_fee = abs(pos.qty) * mult * fill_px * ctx.cost_rate
                if exec_usable_c + act_realized - close_fee <= 0.0:
                    inter_fail = True
                act_avgs[sym] = fill_px
            else:
                act_avgs[sym] = (
                    abs(pos.qty) * pos.avg_entry_price + abs(exec_delta) * fill_px
                ) / abs(rounded_target)
            act_qtys[sym] = rounded_target
            act_eval = _evaluate_portfolio_risk_state(
                state_name="execution_gap_margin_recheck",
                qtys=act_qtys,
                avg_entries=act_avgs,
                multipliers=act_mults,
                cash_usdt=exec_usable_c + act_realized - act_fee,
                eval_prices=act_px,
                interval_lows=act_px,
                interval_highs=act_px,
                margin_schedules=ctx.valid_m_scheds,
                close_reserve_bp=ctx.close_reserve_bp,
                asof_start_ms=t_slot,
            )
            if (
                inter_fail
                or act_eval["equity_usdt"] < act_eval["init_margin_usdt"] + act_eval["close_reserve_usdt"]
                or act_eval["maint_headroom_usdt"] <= 0.0
            ):
                ctx.record_violation(
                    t_slot,
                    sym,
                    "INSUFFICIENT_ENTRY_MARGIN",
                    f"Actual gap-fill execution margin failed at fill_px={fill_px:.6f}: "
                    f"IM+reserve={act_eval['init_margin_usdt'] + act_eval['close_reserve_usdt']:.4f}, "
                    f"fee={act_fee:.4f}, equity={act_eval['equity_usdt']:.4f}",
                )
                ctx.attempt_rows.append(
                    {
                        "run_id": config.run_id,
                        "account_id": config.account_id,
                        "intent_id": eff_intent_id,
                        "group_id": eff_group,
                        "symbol": sym,
                        "slot_open_ms": t_slot,
                        "raw_target_units": raw_target,
                        "rounded_target_units": rounded_target,
                        "skipped_units": exec_delta,
                        "executed_units": 0.0,
                        "held_units": float(pos.qty),
                        "rule_source": rule_source,
                        "rule_hash": rule_hash,
                        "status": "rejected",
                        "reason": "insufficient_execution_margin",
                    }
                )
                ctx.rejection_rows.append(
                    {
                        "run_id": config.run_id,
                        "account_id": config.account_id,
                        "intent_id": eff_intent_id,
                        "group_id": eff_group,
                        "symbol": sym,
                        "timestamp_ms": t_slot,
                        "stage": "execution_margin_recheck",
                        "reasons": "insufficient_execution_margin",
                    }
                )
                if eff_cohort is not None and abs(pos.qty) <= 1e-12:
                    ctx.omitted_cohorts_local.add(eff_cohort)
                group_outcomes.setdefault(eff_group, []).append((sym, False))
                continue

        q_before = pos.qty

        legs_to_apply: list[tuple[str, float, float, str | None]] = (
            [
                ("reverse_close", -q_before, 0.0, pos.cohort_id),
                ("reverse_open", rounded_target, rounded_target, eff_cohort),
            ]
            if is_flip
            else [(action_kind, exec_delta, rounded_target, eff_cohort)]
        )
        tot_r = 0.0
        tot_f = 0.0
        for leg_action, leg_delta, leg_target, leg_cohort in legs_to_apply:
            turn = abs(leg_delta) * mult * fill_px
            fee = turn * ctx.cost_rate
            realized = 0.0
            q_prev = pos.qty
            if leg_action in ("exit", "trim", "reverse_close") or (
                leg_action in ("safety", "terminal")
                and abs(q_prev) > 1e-12
                and math.copysign(1.0, leg_delta) != math.copysign(1.0, q_prev)
            ):
                realized = -leg_delta * mult * (fill_px - pos.avg_entry_price)
                new_q = q_prev + leg_delta
                if abs(new_q) <= 1e-12:
                    new_q = 0.0
                pos.qty = new_q
                if pos.qty == 0.0:
                    pos.avg_entry_price = 0.0
                else:
                    pos.last_fill_price = fill_px
            else:
                new_q = q_prev + leg_delta
                if abs(q_prev) <= 1e-12:
                    pos.avg_entry_price = fill_px
                    pos.qty = new_q
                    pos.last_funding_ms = t_slot
                    pos.last_fill_price = fill_px
                    pos.last_accounting_mark = fill_px
                    ctx.start_episode(
                        pos,
                        open_ms=t_slot,
                        side=1 if new_q > 0 else -1,
                        abs_qty=abs(new_q),
                        role=eff_role,
                        sleeve=primary.sleeve,
                        cohort_id=leg_cohort,
                        initial_risk_usdt=primary.initial_risk_usdt,
                    )
                else:
                    pos.avg_entry_price = (
                        abs(q_prev) * pos.avg_entry_price + abs(leg_delta) * fill_px
                    ) / abs(new_q)
                    pos.qty = new_q
                    pos.last_fill_price = fill_px
                    pos.ep_max_abs_qty = max(pos.ep_max_abs_qty, abs(new_q))
                    if pos.role != eff_role:
                        pos.role = eff_role
                        pos.role_history.append((t_slot, eff_role))

            cash_delta = realized - fee
            ctx.cash_usdt += cash_delta
            ctx.policy_fill_cash_usdt += cash_delta
            ctx.cum_realized_px_pnl += realized
            ctx.cum_fees += fee
            ctx.cum_turnover += turn
            pos.ep_realized_px_pnl += realized
            pos.ep_fees += fee
            pos.ep_turnover += turn
            ctx.fill_signed_deltas[sym] += leg_delta
            ctx.event_cash_deltas.append(cash_delta)
            tot_r += realized
            tot_f += fee

            ctx.fill_rows.append(
                {
                    "run_id": config.run_id,
                    "account_id": config.account_id,
                    "event_id": ctx.next_event_id("fill"),
                    "intent_id": eff_intent_id,
                    "group_id": eff_group,
                    "cohort_id": pos.cohort_id or leg_cohort,
                    "symbol": sym,
                    "sleeve": primary.sleeve,
                    "role": eff_role,
                    "action": leg_action,
                    "decision_ms": eff_dec_ms,
                    "release_ms": eff_rel_ms,
                    "fill_ms": t_slot,
                    "raw_target_units": raw_target,
                    "rounded_target_units": leg_target,
                    "pre_fill_units": float(q_prev),
                    "delta_units": float(leg_delta),
                    "post_fill_units": float(pos.qty),
                    "multiplier": float(mult),
                    "fill_price": fill_px,
                    "turnover_usdt": float(turn),
                    "fee_usdt": float(fee),
                    "realized_px_pnl_usdt": float(realized),
                    "cash_after_usdt": float(ctx.cash_usdt),
                    "dust_adjusted": dust_adjusted,
                    "rule_source": rule_source,
                    "rule_hash": rule_hash,
                }
            )
            if pos.qty == 0.0:
                ctx.validate_full_funding_spell(sym, pos, t_slot)
                ctx.close_episode(pos, t_slot, leg_action)

        ctx.attempt_rows.append(
            {
                "run_id": config.run_id,
                "account_id": config.account_id,
                "intent_id": eff_intent_id,
                "group_id": eff_group,
                "symbol": sym,
                "slot_open_ms": t_slot,
                "raw_target_units": raw_target,
                "rounded_target_units": rounded_target,
                "skipped_units": 0.0,
                "executed_units": float(exec_delta),
                "held_units": float(pos.qty),
                "rule_source": rule_source,
                "rule_hash": rule_hash,
                "status": "filled",
                "reason": "ok",
            }
        )
        slot_fills_applied.append(
            {
                "symbol": sym,
                "group_id": eff_group,
                "pre_qty": float(q_before),
                "post_qty": float(pos.qty),
                "post_avg": float(pos.avg_entry_price),
                "cash_delta": float(tot_r - tot_f),
                "risk_increasing": abs(pos.qty) > abs(q_before) or is_flip,
            }
        )
        group_outcomes.setdefault(eff_group, []).append((sym, True))

    # Log linked-leg partial fill risk if a multi-leg group had mixed fill/skip outcomes.
    for gid, outcomes in group_outcomes.items():
        if len(outcomes) > 1:
            n_ok = sum(1 for _, ok in outcomes if ok)
            if 0 < n_ok < len(outcomes):
                ctx.attempt_rows.append(
                    {
                        "run_id": config.run_id,
                        "account_id": config.account_id,
                        "intent_id": f"group:{gid}",
                        "group_id": gid,
                        "symbol": ",".join(s for s, _ in outcomes),
                        "slot_open_ms": t_slot,
                        "status": "linked_leg_risk",
                        "reason": f"partial_group_fill:{n_ok}/{len(outcomes)}",
                    }
                )

    return slot_fills_applied


__all__ = [
    "execute_slot_intents",
    "invoke_decisions",
]
