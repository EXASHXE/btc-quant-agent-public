"""Pure deterministic trade preview computation; zero order submission."""

from __future__ import annotations

from decimal import Decimal, localcontext

from quant_core.portfolio_risk import InstrumentConstraints, OwnerRiskPolicy, size_position_fixed_r
from quant_core.strategy_contracts import canonical_sha256
from quant_core.trade_planner import (
    PositionContextV1,
    SymbolTradingRulesV1,
    normalize_price,
    parse_decimal,
    plan_trade,
)

from .auth import AuthError
from .readers import risk
from .schemas import Preview, amount, envelope


def _net_rr(plan, rules, reference):
    if not plan.valid or not plan.legs or reference is None:
        return None
    entry = plan.legs[0]
    ref = entry.price or normalize_price(reference, rules.tick_size)
    targets = [leg for leg in plan.legs if leg.role == "TP"]
    stop = next((leg for leg in plan.legs if leg.role == "SL"), None)
    if stop is None or not targets or sum(t.quantity for t in targets) != entry.quantity:
        return None
    with localcontext() as ctx:
        ctx.prec = 64
        sign = 1 if entry.side == "BUY" else -1
        entry_fee = plan.estimated_fee
        profit = (
            sum(
                (
                    sign * (t.stop_price - ref) * t.quantity
                    - t.stop_price * t.quantity * rules.taker_fee_rate
                    for t in targets
                ),
                Decimal(0),
            )
            - entry_fee
        )
        loss = (
            sign * (ref - stop.stop_price) * entry.quantity
            + entry_fee
            + stop.stop_price * entry.quantity * rules.taker_fee_rate
        )
        return amount(profit / loss) if loss > 0 else None


def _exit_policy_summary(payload: Preview) -> str:
    if payload.exit_policy is not None:
        return payload.exit_policy.summary or payload.exit_policy.policy_kind
    if not payload.tp_targets:
        return "DYNAMIC_EXIT_STOP_PROTECTED (NO_FIXED_TP)"
    return f"FIXED_TP_SL ({len(payload.tp_targets)} TP)"


def trade_preview(config, now_ms, payload: Preview, scopes):
    source = ["client_preview", "quant_core.trade_planner", "quant_core.portfolio_risk"]
    exit_summary = _exit_policy_summary(payload)
    if payload.symbol not in config.symbols:
        return envelope(
            source,
            now_ms,
            valid=False,
            rejection_reasons=["SYMBOL_NOT_ENABLED"],
            legs=[],
            plan_sha256=None,
            estimated_fee=None,
            estimated_net_rr=None,
            exit_policy_summary=exit_summary,
            strategy_id=payload.strategy_id,
            trade_mode="DISABLED",
        )
    if payload.use_account and "private_read" not in scopes:
        raise AuthError(403, "PRIVATE_READ_REQUIRED")
    rules = SymbolTradingRulesV1(symbol=payload.symbol, **payload.rules.model_dump())
    is_limit_like = payload.order_type in ("LIMIT", "POST_ONLY_TTL")
    reference = parse_decimal(payload.limit_price if is_limit_like else payload.reference_price)
    stop = parse_decimal(payload.sl_price)
    quantity = parse_decimal(payload.quantity)
    leverage = parse_decimal(payload.leverage)
    # Risk inputs are fractions of equity, matching the Core ABI (e.g. 0.02).
    policy = OwnerRiskPolicy(per_trade_risk_pct=parse_decimal(payload.risk_pct))
    account = positions = orders = position = None
    status = "UNAVAILABLE"
    if payload.use_account:
        status, _, account, positions, orders = risk.snapshot(config, now_ms)
        source.append("account_context")
        if status != "AVAILABLE":
            return envelope(
                source,
                status=status,
                valid=False,
                rejection_reasons=["ACCOUNT_UNAVAILABLE"],
                legs=[],
                plan_sha256=None,
                estimated_fee=None,
                estimated_net_rr=None,
                exit_policy_summary=exit_summary,
                strategy_id=payload.strategy_id,
                trade_mode="DISABLED",
            )
    sizing = size_position_fixed_r(
        account=account,
        positions=positions,
        open_orders=orders,
        symbol=payload.symbol,
        direction="LONG" if payload.side == "BUY" else "SHORT",
        entry_price=normalize_price(reference, rules.tick_size) if reference is not None else None,
        stop_price=normalize_price(stop, rules.tick_size) if stop is not None else None,
        instrument=InstrumentConstraints(
            step_size=rules.step_size,
            tick_size=rules.tick_size,
            min_qty=rules.min_qty,
            min_notional=rules.min_notional,
            max_qty=rules.max_qty,
        ),
        policy=policy,
        now_ms=now_ms,
        instrument_leverage=leverage,
        maintenance_margin_rate=parse_decimal(payload.maintenance_margin_rate),
    )
    reasons = []
    if reference is None or reference <= 0:
        reasons.append("REFERENCE_PRICE_REQUIRED")
    if leverage is not None and not 1 <= leverage <= policy.max_leverage_cap:
        reasons.append("LEVERAGE_OUTSIDE_POLICY")
    if payload.risk_pct is not None and not payload.use_account:
        reasons.append("PRIVATE_ACCOUNT_REQUIRED_FOR_FIXED_R")
    if payload.order_type == "POST_ONLY_TTL" and payload.ttl_ms is None:
        reasons.append("POST_ONLY_TTL_MS_REQUIRED")
    if payload.order_type != "POST_ONLY_TTL" and (
        payload.ttl_ms is not None or payload.fallback_to_taker
    ):
        reasons.append("EXECUTION_TTL_REQUIRES_POST_ONLY_TTL")
    if payload.exit_policy is not None:
        if payload.exit_policy.has_fixed_tp and not payload.tp_targets:
            reasons.append("EXIT_POLICY_FIXED_TP_REQUIRED")
        elif not payload.exit_policy.has_fixed_tp and payload.tp_targets:
            reasons.append("EXIT_POLICY_CONFLICTING_TP_TARGETS")
    if quantity is None:
        quantity = parse_decimal(sizing.quantity)
        if quantity is None:
            reasons.append(sizing.reason_code)
    if account is not None:
        equity = Decimal(account.total_equity_usdt)
        matching = [p for p in positions if p.symbol == payload.symbol]
        if payload.action == "ADD_POSITION" and len(matching) != 1:
            reasons.append("POSITION_CONTEXT_REQUIRED")
        pos = matching[0] if payload.action == "ADD_POSITION" and len(matching) == 1 else None
        position = PositionContextV1(
            symbol=payload.symbol,
            position_qty=abs(Decimal(pos.position_qty)) if pos else Decimal(0),
            position_side=("LONG" if Decimal(pos.position_qty) > 0 else "SHORT") if pos else None,
            entry_price=pos.entry_price if pos else None,
            mark_price=pos.mark_price if pos else None,
            account_equity_usdt=equity if equity > 0 else None,
            risk_unit_usdt=equity * policy.per_trade_risk_pct if equity > 0 else None,
            position_mode="HEDGE" if pos and pos.side != "BOTH" else "ONE_WAY",
        )
        if sizing.status != "OK":
            reasons.append(sizing.reason_code)
        elif quantity is not None and quantity > Decimal(sizing.quantity):
            reasons.append("QUANTITY_EXCEEDS_FIXED_R")
    elif payload.action == "ADD_POSITION":
        reasons.append("POSITION_CONTEXT_REQUIRED")
    if quantity is None:
        return envelope(
            source,
            now_ms,
            valid=False,
            rejection_reasons=list(dict.fromkeys(reasons)),
            legs=[],
            plan_sha256=None,
            estimated_fee=None,
            estimated_net_rr=None,
            exit_policy_summary=exit_summary,
            strategy_id=payload.strategy_id,
            sizing=sizing.to_json_object(),
            trade_mode="DISABLED",
        )

    core_order_type = "LIMIT" if payload.order_type == "POST_ONLY_TTL" else payload.order_type
    core_tif = "GTX" if payload.order_type == "POST_ONLY_TTL" else None
    plan = plan_trade(
        intent_id=payload.intent_id,
        revision=payload.revision,
        account_scope="preview",
        symbol=payload.symbol,
        action=payload.action,
        side=payload.side,
        order_type=core_order_type,
        quantity=quantity,
        rules=rules,
        price=payload.limit_price,
        reference_price=reference,
        sl_price=payload.sl_price,
        tp_targets=[t.model_dump() for t in payload.tp_targets],
        position=position,
        time_in_force=core_tif,
    )
    data = plan.to_dict()
    data["core_plan_valid"] = plan.valid
    data["core_plan_sha256"] = plan.plan_sha256
    data["valid"] = plan.valid and not reasons
    data["rejection_reasons"] = list(dict.fromkeys([*plan.rejection_reasons, *reasons]))
    data["estimated_net_rr"] = _net_rr(plan, rules, reference) if data["valid"] else None
    data["exit_policy_summary"] = exit_summary
    exit_policy_dict = payload.exit_policy.model_dump() if payload.exit_policy else None
    data["exit_policy"] = exit_policy_dict
    data["strategy_id"] = payload.strategy_id
    data["requested_order_type"] = payload.order_type
    execution_hint = (
        {
            "profile": "POST_ONLY_TTL",
            "ttl_ms": payload.ttl_ms,
            "fallback_to_taker": payload.fallback_to_taker,
        }
        if payload.order_type == "POST_ONLY_TTL"
        else {
            "profile": "TAKER" if payload.order_type == "MARKET" else "LIMIT",
            "ttl_ms": None,
            "fallback_to_taker": False,
        }
    )
    data["execution_hint"] = execution_hint
    preview_policy_sha = (
        canonical_sha256(
            {
                "schema": "INFRA20_PREVIEW_POLICY_V1",
                "core_plan_sha256": plan.plan_sha256,
                "legs": data["legs"],
                "strategy_id": payload.strategy_id,
                "requested_order_type": payload.order_type,
                "exit_policy": exit_policy_dict,
                "execution_hint": execution_hint,
                "rules": payload.rules.model_dump(),
                "risk_pct": payload.risk_pct,
                "leverage": payload.leverage,
                "maintenance_margin_rate": payload.maintenance_margin_rate,
                "use_account": payload.use_account,
            }
        )
        if data["valid"]
        else None
    )
    is_v2_policy = (
        payload.order_type == "POST_ONLY_TTL"
        or payload.exit_policy is not None
        or payload.strategy_id is not None
        or payload.ttl_ms is not None
        or payload.fallback_to_taker
        or not payload.tp_targets
    )
    data["preview_policy_sha256"] = preview_policy_sha
    data["plan_sha256"] = (
        (preview_policy_sha if data["valid"] else None) if is_v2_policy else plan.plan_sha256
    )
    data["fee_basis"] = (
        "CORE_ENTRY_FEE; DYNAMIC_EXIT_NO_FIXED_TP"
        if not payload.tp_targets
        else "CORE_ENTRY_FEE; NET_RR_INCLUDES_ASSUMED_TAKER_EXITS"
    )
    data["rules_source"] = "CLIENT_PROVIDED_UNVERIFIED"
    data["sizing"] = sizing.to_json_object()
    data["trade_mode"] = "DISABLED"
    return envelope(source, now_ms, **data)
