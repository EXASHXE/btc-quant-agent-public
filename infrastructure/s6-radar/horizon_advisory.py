"""Plan optional personal advisories from an already published Radar scan."""

from contextlib import suppress
from dataclasses import replace
from decimal import Decimal, DecimalException
import json
import os
import sys

from quant_agent_bridge.advisory_policy import AdvisoryEligibilityPolicyV1, AdvisoryMetadataV1
from quant_agent_bridge.candidate_events import classify_candidate_events
from quant_agent_bridge.context_reader import read_card_context
from quant_core.collector import ORIGIN_GENUINE
from quant_core.model import CARD, digest, encode
from quant_core.opportunity_scoring_v2 import OpportunityCandidateV2, score_opportunities_v2
from quant_core.opportunity_triage import TriageCandidateV2, select_cross_horizon_opportunities
from quant_core.portfolio_risk import (
    ActiveAdvisoryReservationV1,
    InstrumentConstraints,
    OwnerRiskPolicy,
    RiskReservationRequestV1,
    reconcile_active_advisory_reservations,
    reserve_portfolio_risk_batch,
)
from quant_core.regime_router_v2 import RegimeRouterV2
from quant_core.regime_router_v3 import RegimeRouterV3
from quant_core.regime_v3_shadow_telemetry import RegimeV3ShadowTelemetryRecorder, ShadowTelemetryConfig
from quant_core.risk_v1 import filters
from quant_core.strategy_contracts import StrategyContractError, StrategyEvaluationInput
from quant_core.strategy_runtime import CausalAdapterInputProvider, discover_multi_horizon


def parse_owner_advisory(data, symbols):
    if type(data) is not dict or data.keys() - {"eligibility", "instrument_terms"}:
        raise ValueError("INVALID_OWNER_ADVISORY_SECTION")
    policy = AdvisoryEligibilityPolicyV1.parse(data.get("eligibility", {}))
    if policy.allow_unvalidated_personal_advisory and policy.default_risk_profile not in ("CONSERVATIVE_PILOT", "STANDARD"):
        raise ValueError("INVALID_OWNER_ADVISORY_RISK_PROFILE")
    raw = data.get("instrument_terms", {})
    if type(raw) is not dict or raw.keys() - set(symbols):
        raise ValueError("INVALID_OWNER_ADVISORY_INSTRUMENT_TERMS")
    terms = {}
    for symbol, values in raw.items():
        if (type(values) is not dict or values.keys() != {"leverage", "maintenance_margin_rate"}
                or any(type(value) is not str or len(value) > 32 or not value.isascii() for value in values.values())):
            raise ValueError("INVALID_OWNER_ADVISORY_INSTRUMENT_TERMS")
        try:
            leverage, maintenance = Decimal(values["leverage"]), Decimal(values["maintenance_margin_rate"])
            if not (leverage.is_finite() and maintenance.is_finite()
                    and 0 < leverage <= 5 and 0 < maintenance < 1 and maintenance < 1 / leverage):
                raise ValueError("INVALID_OWNER_ADVISORY_INSTRUMENT_TERMS")
        except DecimalException as exc:
            raise ValueError("INVALID_OWNER_ADVISORY_INSTRUMENT_TERMS") from exc
        terms[symbol] = (leverage, maintenance)
    return policy, terms


def active_owner_grant(policy, now_ms):
    return (policy.allow_unvalidated_personal_advisory and not policy.revoked
            and (policy.valid_from_ms is None or policy.valid_from_ms <= now_ms)
            and (policy.valid_until_ms is None or now_ms < policy.valid_until_ms))


def _candidate_card(candidate, control):
    receipt = control["evaluation_receipt"]
    identity = [candidate.symbol, candidate.strategy_id, candidate.strategy_version,
                candidate.direction, candidate.trigger_close_ms]
    episode_id = digest(["HORIZON_ADVISORY_EPISODE_V1", *identity])
    card_id = digest(["HORIZON_ADVISORY_CARD_V1", candidate.to_canonical_dict(),
                      receipt["source_publication_sha256"], control["card_id"]])
    entry = format(candidate.reference_price, "f")
    return {
        "schema": CARD, "card_id": card_id, "symbol": candidate.symbol,
        "strategy": candidate.strategy_id, "strategy_id": candidate.strategy_id,
        "strategy_version": candidate.strategy_version, "horizon_lane": candidate.horizon_lane.value,
        "episode_id": episode_id, "evaluated_ms": control["evaluated_ms"],
        "market_status": "WATCH", "strategy_evaluated": True, "evidence": control["evidence"],
        "evaluation_receipt": receipt, "card_context": control["card_context"],
        "reasons": ["MULTI_HORIZON_CONDITIONAL_RESEARCH_CANDIDATE"],
        "episode": {"episode_id": episode_id, "direction": candidate.direction,
                    "expires_at_ms": candidate.expiry_ms, "state": "WATCH",
                    "horizon_lane": candidate.horizon_lane.value},
        "plan": {"direction": candidate.direction, "entry_low": entry, "entry_high": entry,
                 "hard_stop": format(candidate.invalidation_price, "f"),
                 "invalidation_price": format(candidate.invalidation_price, "f"),
                 "stop_semantics": "INVALIDATION_ALIASED_AS_HARD_STOP",
                 "targets": [{"label": f"TP{index}", "price": format(price, "f")}
                             for index, price in enumerate(candidate.staged_targets, 1)]},
    }


def _log_h3(message):
    with suppress(OSError, ValueError):
        print(message, file=sys.stderr, flush=True)


def _observe_h3(inputs_by_symbol, candidates, *, cycle_ms):
    """Log typed shadow results from the existing acquisition after authoritative planning."""
    router_v3 = RegimeRouterV3()
    recorder = RegimeV3ShadowTelemetryRecorder(ShadowTelemetryConfig(enabled=True), router_v3=router_v3)
    snapshots = {}
    candidate_symbols = {candidate.symbol for candidate, _ in candidates}
    for symbol, inputs in inputs_by_symbol.items():
        try:
            _, record = recorder.observe_with_v2_passthrough(inputs)
            _log_h3(record.to_canonical_json())
            if symbol in candidate_symbols:
                snapshots[symbol] = router_v3.route(inputs)
        except Exception as exc:
            _log_h3(encode({"h3_shadow_error": "REGIME_OBSERVATION", "error_type": type(exc).__name__}))

    score_inputs = []
    for candidate, card_id in candidates:
        snapshot = snapshots.get(candidate.symbol)
        if snapshot is None:
            continue
        try:
            score_inputs.append(OpportunityCandidateV2(
                candidate_id=card_id,
                symbol=candidate.symbol,
                strategy_id=candidate.strategy_id,
                direction=candidate.direction,
                horizon_lane=candidate.horizon_lane,
                regime_snapshot=snapshot,
                source_published_ms=cycle_ms,
                entry_price=candidate.reference_price,
                stop_price=candidate.invalidation_price,
                target_price=candidate.staged_targets[0],
                planned_hold_ms=candidate.expiry_ms - candidate.trigger_close_ms,
                expiry_ms=candidate.expiry_ms,
            ))
        except StrategyContractError as exc:
            _log_h3(encode({"h3_shadow_error": "SCORE_INPUT", "error_type": type(exc).__name__}))

    batch = score_opportunities_v2(score_inputs, tick_ms=cycle_ms)
    _log_h3(encode(batch.to_canonical_dict()))


def plan_horizon_advisories(
    state, root, ledger, controls, source, *, policy, terms, account, tick, now_ms, max_events,
):
    """Bind new candidates to the control publication and reserve headroom before rendering."""
    by_symbol = {card["symbol"]: card for card in controls}
    provider = CausalAdapterInputProvider(
        evidence_db=state / "market_evidence.sqlite", scan_resolver=lambda _: source["scan"],
    )
    generation = provider.acquire(cycle_ms=source["as_of_ms"], symbols=tuple(by_symbol))
    if generation.source_publication_sha256 != source["publication_sha256"]:
        raise ValueError("HORIZON_ADVISORY_PUBLICATION_BINDING")

    lane = "GENUINE" if generation.source_origin == ORIGIN_GENUINE else "SYNTHETIC"
    control_context = {
        symbol: read_card_context(root, card, card_lane=lane, symbols=by_symbol)
        for symbol, card in by_symbol.items()
    }
    router = RegimeRouterV2()
    router_states = {}
    shadow_enabled = os.environ.get("QUANT_H3_PASSIVE_SHADOW") == "1"
    shadow_inputs, shadow_candidates = {}, []
    for symbol, snap in generation.symbols.items():
        try:
            eval_input = StrategyEvaluationInput(
                generation_id=generation.generation_id,
                cycle_ms=generation.cycle_ms,
                bar_cutoff_ms=generation.bar_cutoff_ms,
                symbol=symbol,
                evidence_lane=generation.evidence_lane,
                source_origin=generation.source_origin,
                source_publication_sha256=generation.source_publication_sha256,
                bars=snap.bars,
                funding=snap.funding,
                oi=snap.oi,
                context=snap.legacy_market.context,
            )
            routed = router.route(eval_input)
            if shadow_enabled:
                shadow_inputs[symbol] = eval_input
            router_states[symbol] = {
                "direction": routed.state.direction.value,
                "structure": routed.state.structure.value,
                "volatility": routed.state.volatility.value,
                "liquidity": routed.state.liquidity.value,
                "eligible_strategy_ids": list(routed.eligible_strategy_ids),
                "reason": routed.reason,
            }
        except (StrategyContractError, ValueError, KeyError, TypeError):
            router_states[symbol] = None

    candidates = {}
    discovered = tuple(discover_multi_horizon(generation))
    lane_counts = {"INTRADAY": 0, "SWING_SHORT": 0, "SWING_MEDIUM": 0}
    symbol_horizon_candidates = {symbol: [] for symbol in by_symbol}
    for candidate in discovered:
        card = _candidate_card(candidate, by_symbol[candidate.symbol])
        context = control_context[candidate.symbol] | {"card_id": card["card_id"], "market_status": "WATCH"}
        candidates[card["card_id"]] = (card, context)
        if shadow_enabled:
            shadow_candidates.append((candidate, card["card_id"]))
        if candidate.horizon_lane.value in lane_counts:
            lane_counts[candidate.horizon_lane.value] += 1
        if candidate.symbol in symbol_horizon_candidates:
            symbol_horizon_candidates[candidate.symbol].append({
                "horizon_lane": candidate.horizon_lane.value,
                "strategy_id": candidate.strategy_id,
                "direction": candidate.direction,
                "card_id": card["card_id"],
            })

    selection = select_cross_horizon_opportunities(
        tuple(TriageCandidateV2(card, card["strategy"], card["horizon_lane"], context)
              for card, context in candidates.values())
        + tuple(TriageCandidateV2(card, card["strategy"], "INTRADAY", control_context[symbol])
                for symbol, card in by_symbol.items()),
        tick_ms=tick, now_ms=now_ms,
    )
    picked, standard_controls = [], []
    for opportunity in selection.opportunities:
        is_horizon = opportunity.source_card_id in candidates
        if is_horizon:
            card, context = candidates[opportunity.source_card_id]
            events = classify_candidate_events(card, context, tick_ms=tick)
            if not events:
                continue
        elif policy.default_risk_profile == "STANDARD":
            card = by_symbol[opportunity.symbol]
        else:
            continue

        spec_terms = terms.get(opportunity.symbol)
        market = generation.symbols[opportunity.symbol].legacy_market
        instrument = None
        if spec_terms is not None:
            bounds = filters(market.context["instrument"]["values"])
            instrument = InstrumentConstraints(bounds.step, bounds.tick, bounds.min_qty,
                                               bounds.min_notional, bounds.max_qty)
        leverage, maintenance = spec_terms or (None, None)
        plan = card["plan"]
        entry_bound = "entry_high" if opportunity.direction == "LONG" else "entry_low"
        request = RiskReservationRequestV1(
            opportunity.episode_dedupe_key, opportunity.symbol, opportunity.direction,
            plan.get("entry_fill") or plan.get(entry_bound), plan["hard_stop"], instrument, leverage, maintenance,
            opportunity.horizon_lane, opportunity.strategy_id,
        )
        if is_horizon:
            picked.append((opportunity, card, events[0], request))
        else:
            standard_controls.append(request)

    positions = account.position_snapshots if account is not None else ()
    orders = account.open_orders if account is not None and account.context.status == "FRESH" else None
    contexts, events, statuses = {}, [], {}
    with ledger.transaction() as db:
        db.execute("CREATE TABLE IF NOT EXISTS horizon_advisory_reservations "
                   "(id TEXT PRIMARY KEY, expires_ms INTEGER NOT NULL, payload TEXT NOT NULL)")
        db.execute("DELETE FROM horizon_advisory_reservations WHERE expires_ms<=?", (now_ms,))
        prior = tuple(ActiveAdvisoryReservationV1(**json.loads(raw)) for (raw,) in db.execute(
            "SELECT payload FROM horizon_advisory_reservations ORDER BY id"
        ))
        prior = reconcile_active_advisory_reservations(prior, now_ms=now_ms, open_orders=orders)
        active_episodes = {row.candidate_id for row in prior if row.status == "ACTIVE"}
        picked = [row for row in picked if row[3].candidate_id not in active_episodes]
        picked = picked[:max_events]
        risk_policy = OwnerRiskPolicy.from_profile("CONSERVATIVE_PILOT")
        active_holds = [row for row in prior if row.status == "ACTIVE"]
        batch = reserve_portfolio_risk_batch(
            tuple(row[3] for row in picked), account=account.risk if account is not None else None,
            positions=positions, open_orders=orders, policy=risk_policy, now_ms=now_ms,
            active_reservations=prior,
        )
        for (opportunity, card, event, _), item in zip(picked, batch.items, strict=True):
            statuses[card["card_id"]] = item.sizing.reason_code
            if item.active_reservation is None:
                continue
            record = policy.qualification_for(card["strategy_id"], card["strategy_version"])
            decision = policy.evaluate(
                record, legacy_market_status=card["market_status"], requested_risk_profile=risk_policy.risk_profile,
                conflict_tags=opportunity.conflict_tags, conflicting_opportunity_ids=opportunity.conflicting_opportunity_ids,
                sizing=item.sizing, now_ms=now_ms, card=card,
            )
            if not decision.eligible:
                continue
            metadata = AdvisoryMetadataV1.from_decision(
                decision, authoritative_policy=policy, card=card, sizing=item.sizing,
            )
            reservation = item.active_reservation
            expiry = min(reservation.expires_ms, card["episode"]["expires_at_ms"],
                         policy.valid_until_ms or reservation.expires_ms)
            reservation = replace(reservation, expires_ms=expiry)
            db.execute("INSERT INTO horizon_advisory_reservations VALUES (?,?,?)", (
                reservation.reservation_id, reservation.expires_ms,
                json.dumps(reservation.to_json_object(), sort_keys=True),
            ))
            symbol_terms = terms.get(card["symbol"])
            symbol_leverage = symbol_terms[0] if symbol_terms is not None else None
            contexts[card["card_id"]] = {
                "assessment": opportunity.advisory_assessment(), "advisory_metadata": metadata,
                "authoritative_policy": policy, "binding_sizing": item.sizing,
                "sizing": item.sizing, "risk_policy": risk_policy,
                "instrument_leverage": symbol_leverage,
                "router_state": router_states.get(card["symbol"]),
            }
            active_holds.append(reservation)
            events.append(event)

    summary = {
        "selection": selection.to_json_object(),
        "sizing_status": statuses,
        "horizon_assessment": {
            "coverage_status": "MULTI_HORIZON_COMPLETE",
            "evaluated_symbols": list(by_symbol),
            "source_publication_sha256": generation.source_publication_sha256,
            "lane_counts": lane_counts,
            "count_unit": "candidates",
            "by_symbol": {
                symbol: {
                    "candidates": symbol_horizon_candidates[symbol],
                    "candidate_count": len(symbol_horizon_candidates[symbol]),
                    "router_state": router_states.get(symbol),
                }
                for symbol in by_symbol
            },
        },
    }
    if standard_controls:
        # Size the Frozen B2 control with STANDARD without claiming a new delivery or local hold.
        standard = reserve_portfolio_risk_batch(
            tuple(standard_controls), account=account.risk if account is not None else None,
            positions=positions, open_orders=orders, policy=OwnerRiskPolicy.from_profile("STANDARD"),
            now_ms=now_ms, active_reservations=active_holds,
        )
        summary["standard_control_sizing_status"] = {
            item.candidate_id: item.sizing.reason_code for item in standard.items
        }
    if shadow_enabled:
        try:
            _observe_h3(shadow_inputs, shadow_candidates, cycle_ms=generation.cycle_ms)
        except Exception as exc:
            _log_h3(encode({"h3_shadow_error": "SCORING_BATCH", "error_type": type(exc).__name__}))
    return summary, candidates, contexts, tuple(events)
