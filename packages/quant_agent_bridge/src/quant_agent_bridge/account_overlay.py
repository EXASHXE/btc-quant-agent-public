"""Deterministic Stage 8 account overlay and S8D-R01 6-state stop classifier."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from quant_core.model import digest

from ._primitives import (
    BridgeError,
    card_evidence,
    source_as_of,
)
from .account_model import (
    ACCOUNT_OVERLAY_SCHEMA,
    DECIMAL_RE,
    DIRECTIONS,
    MARKET_STATUSES,
    RADAR_SYMBOLS,
    REFERENCE_DISCLAIMER,
    SHA256_RE,
    dec_str,
    parse_decimal_str,
    require_positive_epoch_ms,
    unconfigured_policy,
    validate_account_risk_policy,
    validate_account_snapshot,
)

CORE_LIMIT_FIELDS = (
    "max_snapshot_age_ms",
    "max_account_gross_notional_usdt",
    "max_account_leverage_ratio",
    "max_symbol_notional_usdt",
    "max_single_trade_risk_usdt",
    "max_concurrent_open_positions",
)

_QUANT_4DP = Decimal("0.0001")
_QUANT_6DP = Decimal("0.000001")
_RECONCILE_TOL = Decimal("0.01")


def _parse_lenient_decimal(value: object) -> tuple[Decimal | None, bool]:
    """Parse canonical decimal string without raising on negative/zero domain checks."""
    if value is None:
        return None, True
    if type(value) is not str or not DECIMAL_RE.fullmatch(value):
        return None, False
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        return None, False
    if not parsed.is_finite():
        return None, False
    return parsed, True


def _dedup_push(target: list[str], item: str) -> None:
    if item not in target:
        target.append(item)


def _valid_order_id(order: dict[str, Any]) -> str | None:
    raw_id = order.get("client_order_id_sha256")
    return raw_id if (type(raw_id) is str and SHA256_RE.fullmatch(raw_id)) else None


def _norm_dec_sig(value: object) -> tuple[str, Any]:
    if value is None:
        return ("NONE", None)
    parsed, ok = _parse_lenient_decimal(value)
    if ok and parsed is not None:
        return ("DEC", Decimal(0) if parsed == 0 else parsed.normalize())
    return ("RAW", repr(value))


def _canonical_order_signature(order: dict[str, Any]) -> tuple[Any, ...]:
    return (
        order.get("symbol"),
        order.get("position_side"),
        order.get("side"),
        order.get("order_type"),
        (type(order.get("reduce_only")).__name__, order.get("reduce_only")),
        (type(order.get("close_position")).__name__, order.get("close_position")),
        order.get("working_type"),
        _norm_dec_sig(order.get("stop_price")),
        _norm_dec_sig(order.get("orig_qty")),
        _norm_dec_sig(order.get("executed_qty")),
        _norm_dec_sig(order.get("price")),
        order.get("status"),
    )


def _reconcile_candidate_identities(
    candidates: list[dict[str, Any]],
    open_orders: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], set[str], list[str], list[str], bool]:
    """Reconcile all open_orders sharing non-null IDs with candidates before branch routing."""
    candidate_ids = {oid for order in candidates if (oid := _valid_order_id(order)) is not None}
    records_by_id: dict[str, list[tuple[Any, ...]]] = {}
    for order in open_orders:
        oid = _valid_order_id(order)
        if oid is not None and oid in candidate_ids:
            records_by_id.setdefault(oid, []).append(_canonical_order_signature(order))

    conflicted_ids: set[str] = set()
    unknown_reasons: list[str] = []
    advisory_warnings: list[str] = []
    has_stray = False
    for oid, sigs in records_by_id.items():
        if len(set(sigs)) > 1:
            conflicted_ids.add(oid)
            _dedup_push(unknown_reasons, "CONFLICTING_DUPLICATE_ORDER_ID")
            _dedup_push(advisory_warnings, "CONFLICTING_DUPLICATE_ORDER_ID")
            has_stray = True
        elif len(sigs) > 1:
            _dedup_push(advisory_warnings, "DUPLICATE_STOP_ORDER_ID_DEDUPLICATED")

    seen_dedup_ids: set[str] = set()
    reconciled_candidates: list[dict[str, Any]] = []
    for order in candidates:
        oid = _valid_order_id(order)
        if oid is not None:
            if oid in conflicted_ids or oid in seen_dedup_ids:
                continue
            seen_dedup_ids.add(oid)
        reconciled_candidates.append(order)

    return reconciled_candidates, conflicted_ids, unknown_reasons, advisory_warnings, has_stray


def classify_position_stop(
    leg: dict[str, Any],
    open_orders: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[str]]:
    """Classify one non-zero position leg into exact S8D-F01 6-state StopProtectionStatus.

    Enforces all S8D-R01 semantic checks directly (defense-in-depth):
      - Positive stop_price (> 0) and nonnegative quantities
      - Rejects executed_qty > orig_qty and non-close_position orig_qty <= 0
      - Rejects exhausted active orders (orig_qty == executed_qty)
      - Reconciles non-null client_order_id_sha256 across all open_orders before branch routing
      - Prevents null-ID orders from summing to inflate coverage
    """
    pos_amt = parse_decimal_str(leg.get("position_amt"), nullable=False)
    assert pos_amt is not None
    if pos_amt == 0:
        raise BridgeError("ACCOUNT_SNAPSHOT_INVALID")

    symbol = leg["symbol"]
    position_side = leg["position_side"]
    abs_pos = abs(pos_amt)
    expected_side = "SELL" if pos_amt > 0 else "BUY"

    candidates = [
        order
        for order in open_orders
        if (
            order.get("symbol") == symbol
            and order.get("position_side") == position_side
            and order.get("side") == expected_side
            and order.get("order_type") in {"STOP_MARKET", "STOP", "TRAILING_STOP_MARKET"}
            and (order.get("reduce_only") is True or order.get("close_position") is True)
        )
    ]

    if not candidates:
        return (
            {
                "symbol": symbol,
                "position_side": position_side,
                "position_amt": leg["position_amt"],
                "stop_protection_status": "NO_PROTECTIVE_STOP",
                "reason_code": "NO_CANDIDATE_STOP_ORDER",
                "candidate_order_count": 0,
                "verified_stop_market_remaining_qty": "0",
            },
            [],
        )

    leg_mark, leg_mark_ok = _parse_lenient_decimal(leg.get("mark_price"))
    if not leg_mark_ok or (leg_mark is not None and leg_mark <= 0):
        leg_mark = None

    (
        reconciled_candidates,
        conflicted_ids,
        unknown_reasons,
        advisory_warnings,
        has_stray_nonqualifying,
    ) = _reconcile_candidate_identities(candidates, open_orders)

    invalid_reasons: list[str] = []
    uncertain_reasons: list[str] = []
    dedup_stop_market_by_id: dict[str, Decimal] = {}
    verified_close_ids: set[str] = set()
    null_id_close_position_count = 0

    for order in reconciled_candidates:
        order_type = order["order_type"]
        close_pos = order.get("close_position") is True
        working_type = order.get("working_type")

        stop_price, stop_ok = _parse_lenient_decimal(order.get("stop_price"))
        orig_qty, orig_ok = _parse_lenient_decimal(order.get("orig_qty"))
        executed_qty, exec_ok = _parse_lenient_decimal(order.get("executed_qty"))
        price_val, price_ok = _parse_lenient_decimal(order.get("price"))

        # S8D-R01 Conditions 1, 2, 4: domain & anomaly checks.
        if not stop_ok or not orig_ok or not exec_ok or not price_ok:
            invalid_reasons.append("MALFORMED_ORDER_NUMERIC_FIELD")
            has_stray_nonqualifying = True
            continue
        if price_val is not None and price_val < 0:
            invalid_reasons.append("NEGATIVE_ORDER_PRICE")
            has_stray_nonqualifying = True
            continue
        if stop_price is not None and stop_price <= 0:
            invalid_reasons.append("INVALID_NONPOSITIVE_STOP_PRICE")
            has_stray_nonqualifying = True
            continue
        if (orig_qty is not None and orig_qty < 0) or (
            executed_qty is not None and executed_qty < 0
        ):
            invalid_reasons.append("NEGATIVE_ORDER_QUANTITY")
            has_stray_nonqualifying = True
            continue
        if orig_qty is not None and executed_qty is not None and executed_qty > orig_qty:
            invalid_reasons.append("EXECUTED_QTY_EXCEEDS_ORIG_QTY")
            has_stray_nonqualifying = True
            continue
        if not close_pos and orig_qty is not None and orig_qty <= 0:
            invalid_reasons.append("NONPOSITIVE_ORIG_QTY")
            has_stray_nonqualifying = True
            continue
        if (
            not close_pos
            and orig_qty is not None
            and executed_qty is not None
            and executed_qty == orig_qty
        ):
            invalid_reasons.append("EXHAUSTED_ACTIVE_ORDER_ANOMALY")
            has_stray_nonqualifying = True
            continue

        # Step 2: Reference price & protective trigger direction.
        reference_price = leg_mark if working_type == "MARK_PRICE" else None
        if reference_price is None:
            invalid_reasons.append(
                "UNVERIFIED_WORKING_TYPE"
                if working_type != "MARK_PRICE"
                else "REFERENCE_MARK_PRICE_UNKNOWN"
            )
            has_stray_nonqualifying = True
            continue
        if stop_price is None:
            invalid_reasons.append("STOP_PRICE_UNKNOWN")
            has_stray_nonqualifying = True
            continue
        if pos_amt > 0 and stop_price >= reference_price:
            invalid_reasons.append("NONPROTECTIVE_TRIGGER_SIDE_LONG")
            has_stray_nonqualifying = True
            continue
        if pos_amt < 0 and stop_price <= reference_price:
            invalid_reasons.append("NONPROTECTIVE_TRIGGER_SIDE_SHORT")
            has_stray_nonqualifying = True
            continue

        # Protective trigger confirmed; inspect order type & identity/quantity.
        if order_type == "STOP":
            uncertain_reasons.append("STOP_LIMIT_FILL_NOT_GUARANTEED")
            has_stray_nonqualifying = True
            continue
        if order_type == "TRAILING_STOP_MARKET":
            uncertain_reasons.append("TRAILING_STOP_SEMANTICS_UNKNOWN")
            has_stray_nonqualifying = True
            continue

        # Protective STOP_MARKET order.
        raw_id = order.get("client_order_id_sha256")
        valid_id = raw_id if (type(raw_id) is str and SHA256_RE.fullmatch(raw_id)) else None

        if close_pos:
            if valid_id is not None:
                if valid_id in verified_close_ids:
                    _dedup_push(advisory_warnings, "DUPLICATE_STOP_ORDER_ID_DEDUPLICATED")
                verified_close_ids.add(valid_id)
            else:
                null_id_close_position_count += 1
            continue

        if orig_qty is None or executed_qty is None:
            unknown_reasons.append("STOP_ORDER_QTY_UNKNOWN")
            has_stray_nonqualifying = True
            continue

        remaining = orig_qty - executed_qty
        if remaining <= 0:
            invalid_reasons.append("EXHAUSTED_ACTIVE_ORDER_ANOMALY")
            has_stray_nonqualifying = True
            continue

        # S8D-R01 Condition 3: Require trustworthy ID for summation; deduplicate identical IDs.
        if valid_id is None:
            unknown_reasons.append("STOP_ORDER_IDENTITY_UNKNOWN")
            has_stray_nonqualifying = True
            continue
        if valid_id in conflicted_ids:
            unknown_reasons.append("CONFLICTING_DUPLICATE_ORDER_ID")
            has_stray_nonqualifying = True
            continue
        if valid_id in dedup_stop_market_by_id:
            if dedup_stop_market_by_id[valid_id] == remaining:
                _dedup_push(advisory_warnings, "DUPLICATE_STOP_ORDER_ID_DEDUPLICATED")
            else:
                dedup_stop_market_by_id.pop(valid_id)
                conflicted_ids.add(valid_id)
                unknown_reasons.append("CONFLICTING_DUPLICATE_ORDER_ID")
                has_stray_nonqualifying = True
            continue
        dedup_stop_market_by_id[valid_id] = remaining

    if null_id_close_position_count > 1 and not verified_close_ids:
        unknown_reasons.append("AMBIGUOUS_NULL_ID_CLOSE_POSITION_ORDERS")
        has_stray_nonqualifying = True
        has_verified_close_position = False
    else:
        has_verified_close_position = bool(verified_close_ids) or (
            null_id_close_position_count == 1
        )
        if null_id_close_position_count > 1 and verified_close_ids:
            has_stray_nonqualifying = True

    verified_remaining = sum(dedup_stop_market_by_id.values(), Decimal(0))

    if has_verified_close_position:
        status = "VERIFIED_FULL_STOP_MARKET"
        reason_code = "VERIFIED_CLOSE_POSITION_STOP_MARKET"
        verified_qty_str = "FULL_CLOSE_POSITION"
    elif verified_remaining >= abs_pos and verified_remaining > 0:
        status = "VERIFIED_FULL_STOP_MARKET"
        reason_code = "VERIFIED_QTY_COVERED_STOP_MARKET"
        verified_qty_str = dec_str(verified_remaining)
    elif unknown_reasons:
        status = "CANDIDATE_QTY_UNKNOWN"
        reason_code = unknown_reasons[0]
        verified_qty_str = "UNKNOWN"
    elif verified_remaining > 0:
        status = "PARTIAL_STOP_COVERAGE"
        reason_code = "PARTIAL_STOP_MARKET_COVERAGE"
        verified_qty_str = dec_str(verified_remaining)
    elif uncertain_reasons:
        status = "UNCERTAIN_STOP_LIMIT_EXECUTION"
        reason_code = uncertain_reasons[0]
        verified_qty_str = "0"
    else:
        status = "INVALID_NONPROTECTIVE_TRIGGER"
        reason_code = invalid_reasons[0] if invalid_reasons else "INVALID_STOP_TRIGGER"
        verified_qty_str = "0"

    if status == "VERIFIED_FULL_STOP_MARKET" and has_stray_nonqualifying:
        _dedup_push(advisory_warnings, "STRAY_NONQUALIFYING_STOP_ORDER_PRESENT")

    assessment = {
        "symbol": symbol,
        "position_side": position_side,
        "position_amt": leg["position_amt"],
        "stop_protection_status": status,
        "reason_code": reason_code,
        "candidate_order_count": len(candidates),
        "verified_stop_market_remaining_qty": verified_qty_str,
    }
    return assessment, advisory_warnings


def _compute_limits_coverage(policy: dict[str, Any]) -> tuple[str, list[str]]:
    unconfigured: list[str] = []
    configured_count = 0
    for field in CORE_LIMIT_FIELDS:
        if field == "max_single_trade_risk_usdt":
            has_risk = (
                policy["max_single_trade_risk_usdt"] is not None
                or policy["max_single_trade_risk_pct_equity"] is not None
            )
            if has_risk:
                configured_count += 1
            else:
                unconfigured.append(field)
        else:
            if policy[field] is not None:
                configured_count += 1
            else:
                unconfigured.append(field)

    if configured_count == 0:
        return "UNCONFIGURED", unconfigured
    if configured_count < len(CORE_LIMIT_FIELDS):
        return "PARTIAL", unconfigured
    return "COMPLETE", unconfigured


def _compute_freshness(
    snapshot: dict[str, Any] | None,
    policy: dict[str, Any],
    query_now_ms: int,
) -> tuple[int | str, str]:
    if snapshot is None:
        return "UNKNOWN", "UNAVAILABLE"
    venue_ms = snapshot["venue_update_ms"]
    if venue_ms is None:
        return "UNKNOWN", "UNKNOWN_MISSING_VENUE_TIMESTAMP"
    if query_now_ms < venue_ms:
        return "UNKNOWN", "UNKNOWN_CLOCK_SKEW"
    age_ms = query_now_ms - venue_ms
    max_age = policy["max_snapshot_age_ms"]
    if max_age is None:
        return age_ms, "UNKNOWN_NO_THRESHOLD_CONFIGURED"
    if age_ms > max_age:
        return age_ms, "STALE_EXCEEDS_CONFIGURED_THRESHOLD"
    return age_ms, "FRESH_WITHIN_CONFIGURED_THRESHOLD"


def _leg_gross_notional(leg: dict[str, Any]) -> Decimal | None:
    if leg["notional_usdt"] is not None:
        return abs(Decimal(leg["notional_usdt"]))
    if leg["mark_price"] is not None:
        return abs(Decimal(leg["position_amt"])) * abs(Decimal(leg["mark_price"]))
    return None


def _evaluate_snapshot_diagnostics(
    snapshot: dict[str, Any],
    policy: dict[str, Any],
    *,
    include_stray_advisory: bool = True,
) -> dict[str, Any]:
    modes = snapshot["account_modes"]
    collateral = snapshot["collateral_summary"]
    assets = snapshot["assets"]
    positions = snapshot["positions"]
    open_orders = snapshot["open_orders"]
    income = snapshot["recent_income_summary"]

    pos_mode = modes["position_mode"]
    multi_assets = modes["multi_assets_margin"]

    blocking_reasons: list[str] = []
    warnings: list[str] = []

    # Credit asset / BNFCR separation.
    credit_total = Decimal(0)
    has_credit_entry = False
    has_nonzero_credit = False
    has_non_usdt_asset = False
    for asset in assets:
        if asset["asset"] != "USDT":
            has_non_usdt_asset = True
        if asset["is_credit_asset"] or asset["asset"] == "BNFCR":
            has_credit_entry = True
            wb = parse_decimal_str(asset["wallet_balance"], nullable=True)
            if wb is not None:
                credit_total += wb
                if wb != 0:
                    has_nonzero_credit = True

    if has_nonzero_credit or (has_credit_entry and credit_total != 0):
        _dedup_push(warnings, "BNFCR_CREDIT_PRESENT")

    if multi_assets is True:
        _dedup_push(warnings, "MULTI_ASSETS_MARGIN_ACTIVE")
        if has_non_usdt_asset:
            _dedup_push(warnings, "NON_USDT_COLLATERAL_HAIRCUT_UNKNOWN")

    # Balance reconciliation in Single-Asset USDT mode.
    wallet_d = parse_decimal_str(collateral["total_wallet_balance_usdt"], nullable=True)
    unrealized_d = parse_decimal_str(collateral["total_unrealized_pnl_usdt"], nullable=True)
    margin_d = parse_decimal_str(collateral["total_margin_balance_usdt"], nullable=True)
    avail_d = parse_decimal_str(collateral["available_balance_usdt"], nullable=True)
    maint_d = parse_decimal_str(collateral["total_maint_margin_usdt"], nullable=True)

    if (
        multi_assets is False
        and wallet_d is not None
        and unrealized_d is not None
        and margin_d is not None
        and abs((wallet_d + unrealized_d) - margin_d) > _RECONCILE_TOL
    ):
        _dedup_push(warnings, "BALANCE_RECONCILIATION_MISMATCH")

    if margin_d is None or avail_d is None or maint_d is None or pos_mode == "UNKNOWN" or multi_assets is None:
        _dedup_push(warnings, "MISSING_CRITICAL_ACCOUNT_FIELDS")

    if margin_d is not None and margin_d <= 0:
        _dedup_push(
            blocking_reasons,
            f"CRITICAL_NONPOSITIVE_MARGIN_BALANCE:observed={dec_str(margin_d)}",
        )

    # Active position legs & notionals (all symbols, including non-radar).
    nonzero_legs: list[dict[str, Any]] = []
    open_symbols: set[str] = set()
    gross_sum = Decimal(0)
    net_sum = Decimal(0)
    radar_gross = Decimal(0)
    non_radar_gross = Decimal(0)
    notional_incomplete = False

    assessments: list[dict[str, Any]] = []
    unprotected: list[dict[str, Any]] = []
    enforced_stop = policy["require_existing_positions_stop_protected"] is True

    for leg in positions:
        amt = Decimal(leg["position_amt"])
        if amt == 0:
            continue
        nonzero_legs.append(leg)
        open_symbols.add(leg["symbol"])

        if pos_mode == "ONE_WAY" and leg["position_side"] in {"LONG", "SHORT"} or pos_mode == "HEDGE" and leg["position_side"] == "BOTH":
            _dedup_push(warnings, "POSITION_MODE_CONFLICT")

        if multi_assets is True and leg["margin_type"] == "ISOLATED":
            _dedup_push(warnings, "MULTI_ASSET_ISOLATED_CONFLICT")

        if leg["mark_price"] is None or leg["liquidation_price"] is None:
            _dedup_push(warnings, "MISSING_CRITICAL_ACCOUNT_FIELDS")

        notional = _leg_gross_notional(leg)
        if notional is None:
            notional_incomplete = True
            _dedup_push(warnings, "MISSING_CRITICAL_ACCOUNT_FIELDS")
        else:
            gross_sum += notional
            sign = Decimal(1) if amt > 0 else Decimal(-1)
            net_sum += sign * notional
            if leg["in_quant_radar_universe"]:
                radar_gross += notional
            else:
                non_radar_gross += notional

        assess, stop_warnings = classify_position_stop(leg, open_orders)
        assessments.append(assess)
        for sw in stop_warnings:
            if include_stray_advisory or sw != "STRAY_NONQUALIFYING_STOP_ORDER_PRESENT":
                _dedup_push(warnings, sw)
        if assess["stop_protection_status"] != "VERIFIED_FULL_STOP_MARKET":
            unprotected.append(
                {
                    "symbol": assess["symbol"],
                    "position_side": assess["position_side"],
                    "position_amt": assess["position_amt"],
                    "coverage_status": assess["stop_protection_status"],
                    "reason_code": assess["reason_code"],
                }
            )
            if enforced_stop:
                _dedup_push(
                    blocking_reasons,
                    (
                        "STOP_PROTECTION_NOT_VERIFIED:"
                        f"{assess['symbol']}:{assess['position_side']}:"
                        f"{assess['stop_protection_status']}:{assess['reason_code']}"
                    ),
                )
            else:
                _dedup_push(warnings, "UNPROTECTED_POSITION_DETECTED")
                _dedup_push(warnings, assess["stop_protection_status"])

    if notional_incomplete:
        gross_str = "UNKNOWN"
        net_str = "UNKNOWN"
        radar_str = "UNKNOWN"
        non_radar_str = "UNKNOWN"
        eff_lev_d: Decimal | None = None
        eff_lev_str = "UNKNOWN"
    else:
        gross_str = dec_str(gross_sum)
        net_str = dec_str(net_sum)
        radar_str = dec_str(radar_gross)
        non_radar_str = dec_str(non_radar_gross)
        if margin_d is not None and margin_d > 0:
            eff_lev_d = (gross_sum / margin_d).quantize(_QUANT_4DP, rounding=ROUND_HALF_UP)
            eff_lev_str = dec_str(eff_lev_d)
        else:
            eff_lev_d = None
            eff_lev_str = "UNKNOWN"

    if maint_d is not None and margin_d is not None and margin_d > 0:
        margin_ratio_str = dec_str((maint_d / margin_d).quantize(_QUANT_6DP, rounding=ROUND_HALF_UP))
    else:
        margin_ratio_str = "UNKNOWN"

    # Account-level policy cap checks.
    if policy["max_account_gross_notional_usdt"] is not None:
        cap = Decimal(policy["max_account_gross_notional_usdt"])
        if notional_incomplete:
            _dedup_push(warnings, "MISSING_CRITICAL_ACCOUNT_FIELDS")
        elif gross_sum > cap:
            _dedup_push(
                blocking_reasons,
                f"GROSS_NOTIONAL_EXCEEDS_LIMIT:observed={gross_str},limit={dec_str(cap)}",
            )

    if policy["max_account_leverage_ratio"] is not None:
        cap = Decimal(policy["max_account_leverage_ratio"])
        if eff_lev_d is None:
            _dedup_push(warnings, "MISSING_CRITICAL_ACCOUNT_FIELDS")
        elif eff_lev_d > cap:
            _dedup_push(
                blocking_reasons,
                f"ACCOUNT_LEVERAGE_EXCEEDS_LIMIT:observed={eff_lev_str},limit={dec_str(cap)}",
            )

    if policy["max_concurrent_open_positions"] is not None:
        cap_pos = policy["max_concurrent_open_positions"]
        if len(nonzero_legs) > cap_pos:
            _dedup_push(
                blocking_reasons,
                f"CONCURRENT_POSITIONS_EXCEEDS_LIMIT:observed={len(nonzero_legs)},limit={cap_pos}",
            )

    if policy["max_daily_realized_loss_usdt"] is not None:
        cap_loss = Decimal(policy["max_daily_realized_loss_usdt"])
        if income is None:
            _dedup_push(warnings, "UNKNOWN_INCOME_WINDOW_UNAVAILABLE")
        elif income["completeness"] == "PARTIAL":
            _dedup_push(warnings, "UNKNOWN_PARTIAL_INCOME_WINDOW")
        elif income["completeness"] != "COMPLETE" or income["net_realized_usdt"] is None:
            _dedup_push(warnings, "UNKNOWN_INCOME_WINDOW_UNAVAILABLE")
        else:
            net_realized = Decimal(income["net_realized_usdt"])
            if net_realized < -cap_loss:
                _dedup_push(
                    blocking_reasons,
                    f"DAILY_REALIZED_LOSS_EXCEEDS_LIMIT:observed={dec_str(net_realized)},limit={dec_str(-cap_loss)}",
                )

    portfolio_metrics = {
        "total_margin_balance_usdt": dec_str(margin_d) if margin_d is not None else "UNKNOWN",
        "available_balance_usdt": dec_str(avail_d) if avail_d is not None else "UNKNOWN",
        "credit_wallet_balance_usdt": dec_str(credit_total),
        "total_gross_notional_usdt": gross_str,
        "total_net_notional_usdt": net_str,
        "radar_universe_gross_notional_usdt": radar_str,
        "non_radar_gross_notional_usdt": non_radar_str,
        "effective_account_leverage": eff_lev_str,
        "margin_ratio": margin_ratio_str,
        "open_leg_count": len(nonzero_legs),
        "open_symbol_count": len(open_symbols),
        "notional_incomplete": notional_incomplete,
    }

    return {
        "margin_balance": margin_d,
        "nonzero_legs": nonzero_legs,
        "portfolio_metrics": portfolio_metrics,
        "position_stop_assessments": assessments,
        "unprotected_positions": unprotected,
        "blocking_reasons": blocking_reasons,
        "warnings": warnings,
    }


def compute_portfolio_summary(
    snapshot: dict[str, Any],
    query_now_ms: int,
    policy: dict[str, Any] | None = None,
    *,
    include_open_orders: bool = True,
) -> dict[str, Any]:
    """Compute deterministic portfolio exposure & 6-state stop summary without a specific card."""
    require_positive_epoch_ms(query_now_ms, nullable=False, error_code="INVALID_ARGUMENT")
    if type(include_open_orders) is not bool:
        raise BridgeError("INVALID_ARGUMENT")
    valid_snapshot = validate_account_snapshot(snapshot)
    valid_policy = (
        unconfigured_policy() if policy is None else validate_account_risk_policy(policy)
    )

    age_ms, freshness_status = _compute_freshness(valid_snapshot, valid_policy, query_now_ms)
    limits_coverage, unconfigured_limits = _compute_limits_coverage(valid_policy)
    diag = _evaluate_snapshot_diagnostics(valid_snapshot, valid_policy)

    anchor = {
        "snapshot_id": valid_snapshot["snapshot_id"],
        "source_lane": valid_snapshot["provenance"]["source_lane"],
        "evidence_tag": valid_snapshot["provenance"]["evidence_tag"],
        "captured_local_ms": valid_snapshot["captured_local_ms"],
        "venue_update_ms": valid_snapshot["venue_update_ms"],
        "snapshot_age_ms": age_ms,
        "snapshot_freshness_status": freshness_status,
        "position_mode": valid_snapshot["account_modes"]["position_mode"],
        "multi_assets_margin": valid_snapshot["account_modes"]["multi_assets_margin"],
    }

    return {
        "account_snapshot_anchor": anchor,
        "policy_source": valid_policy["policy_source"],
        "stop_protection_policy_enforced": (
            valid_policy["require_existing_positions_stop_protected"] is True
        ),
        "limits_coverage": limits_coverage,
        "unconfigured_limits": unconfigured_limits,
        "blocking_reasons": diag["blocking_reasons"],
        "warnings": diag["warnings"],
        "portfolio_metrics": diag["portfolio_metrics"],
        "position_stop_assessments": diag["position_stop_assessments"],
        "unprotected_positions": diag["unprotected_positions"],
        "assets": valid_snapshot["assets"],
        "positions": valid_snapshot["positions"],
        "open_orders": valid_snapshot["open_orders"] if include_open_orders else None,
    }


def _compute_symbol_exposure(
    symbol: str,
    plan_direction: str | None,
    nonzero_legs: list[dict[str, Any]],
) -> dict[str, Any]:
    sym_legs = [leg for leg in nonzero_legs if leg["symbol"] == symbol]
    existing_legs = [
        {
            "position_side": leg["position_side"],
            "position_amt": leg["position_amt"],
            "margin_type": leg["margin_type"],
        }
        for leg in sym_legs
    ]
    gross = Decimal(0)
    incomplete = False
    has_long = False
    has_short = False
    for leg in sym_legs:
        amt = Decimal(leg["position_amt"])
        if amt > 0:
            has_long = True
        elif amt < 0:
            has_short = True
        notional = _leg_gross_notional(leg)
        if notional is None:
            incomplete = True
        else:
            gross += notional

    if not sym_legs:
        alignment = "FLAT"
    elif plan_direction is None:
        alignment = "NO_PLAN_DIRECTION"
    elif has_long and has_short:
        alignment = "HEDGE_BOTH_SIDES_OPEN"
    elif (plan_direction == "LONG" and has_long) or (plan_direction == "SHORT" and has_short):
        alignment = "SAME_DIRECTION_EXISTING"
    else:
        alignment = "OPPOSITE_DIRECTION_CONFLICT"

    return {
        "symbol": symbol,
        "existing_legs": existing_legs,
        "symbol_gross_notional_usdt": "UNKNOWN" if incomplete else dec_str(gross),
        "alignment_status": alignment,
    }


def _compute_passive_plan_reference(
    card: dict[str, Any],
    plan_direction: str | None,
    policy: dict[str, Any],
    margin_balance: Decimal | None,
) -> dict[str, Any] | None:
    if card["market_status"] != "EXECUTABLE":
        return None
    plan = card.get("plan")
    if type(plan) is not dict or plan_direction not in DIRECTIONS:
        return None
    low = parse_decimal_str(plan.get("entry_low"), nullable=True, error_code="INVALID_CARD_SCHEMA")
    high = parse_decimal_str(plan.get("entry_high"), nullable=True, error_code="INVALID_CARD_SCHEMA")
    stop = parse_decimal_str(plan.get("hard_stop"), nullable=True, error_code="INVALID_CARD_SCHEMA")
    if low is None or high is None or stop is None:
        return None

    worst_entry = high if plan_direction == "LONG" else low
    if worst_entry <= 0:
        return None
    stop_dist_abs = abs(worst_entry - stop)
    if stop_dist_abs <= 0:
        return None
    stop_dist_pct = (stop_dist_abs / worst_entry).quantize(_QUANT_6DP, rounding=ROUND_HALF_UP)

    risk_budget: Decimal | None = None
    if policy["max_single_trade_risk_usdt"] is not None:
        risk_budget = Decimal(policy["max_single_trade_risk_usdt"])
    elif policy["max_single_trade_risk_pct_equity"] is not None and margin_balance is not None and margin_balance > 0:
        risk_budget = margin_balance * Decimal(policy["max_single_trade_risk_pct_equity"])

    if risk_budget is not None and risk_budget > 0:
        budget_str = dec_str(risk_budget)
        ref_qty_str = dec_str((risk_budget / stop_dist_abs).quantize(_QUANT_6DP, rounding=ROUND_HALF_UP))
    else:
        budget_str = "UNKNOWN"
        ref_qty_str = "UNKNOWN"

    return {
        "worst_case_entry_price": dec_str(worst_entry),
        "hard_stop": dec_str(stop),
        "stop_distance_abs": dec_str(stop_dist_abs),
        "stop_distance_pct": dec_str(stop_dist_pct),
        "risk_budget_usdt": budget_str,
        "reference_max_base_qty": ref_qty_str,
        "reference_disclaimer": REFERENCE_DISCLAIMER,
    }


def _validate_card_for_overlay(card: dict[str, Any]) -> tuple[str, str | None]:
    if type(card) is not dict:
        raise BridgeError("INVALID_CARD_SCHEMA")
    evidence = card_evidence(card)
    card_id = card.get("card_id")
    if type(card_id) is not str or not SHA256_RE.fullmatch(card_id):
        raise BridgeError("INVALID_CARD_SCHEMA")
    symbol = card.get("symbol")
    if type(symbol) is not str or symbol not in RADAR_SYMBOLS:
        raise BridgeError("INVALID_CARD_SCHEMA")
    status = card.get("market_status")
    if type(status) is not str or status not in MARKET_STATUSES:
        raise BridgeError("INVALID_CARD_SCHEMA")
    require_positive_epoch_ms(card.get("evaluated_ms"), nullable=False, error_code="INVALID_CARD_SCHEMA")

    plan = card.get("plan")
    episode = card.get("episode")
    plan_direction: str | None = None
    if type(plan) is dict and plan.get("direction") is not None:
        plan_direction = plan.get("direction")
    elif type(episode) is dict and episode.get("direction") is not None:
        plan_direction = episode.get("direction")
    if plan_direction is not None and plan_direction not in DIRECTIONS:
        raise BridgeError("INVALID_CARD_SCHEMA")
    return evidence, plan_direction


def compute_account_overlay(
    card: dict[str, Any],
    snapshot: dict[str, Any] | None,
    policy: dict[str, Any] | None,
    query_now_ms: int,
) -> dict[str, Any]:
    """Compute deterministic AccountSuitabilityOverlayV1 for an immutable Core card."""
    require_positive_epoch_ms(query_now_ms, nullable=False, error_code="INVALID_ARGUMENT")
    market_evidence, plan_direction = _validate_card_for_overlay(card)
    valid_policy = (
        unconfigured_policy() if policy is None else validate_account_risk_policy(policy)
    )
    valid_snapshot = None if snapshot is None else validate_account_snapshot(snapshot)

    limits_coverage, unconfigured_limits = _compute_limits_coverage(valid_policy)
    age_ms, freshness_status = _compute_freshness(valid_snapshot, valid_policy, query_now_ms)
    enforced_stop = valid_policy["require_existing_positions_stop_protected"] is True

    market_card_anchor = {
        "card_id": card["card_id"],
        "symbol": card["symbol"],
        "market_status": card["market_status"],
        "market_evidence": market_evidence,
        "evaluated_ms": card["evaluated_ms"],
        "source_as_of_ms": source_as_of(card),
        "plan_direction": plan_direction,
    }

    if valid_snapshot is None:
        account_snapshot_anchor = {
            "snapshot_id": None,
            "source_lane": "UNAVAILABLE",
            "evidence_tag": "UNAVAILABLE",
            "captured_local_ms": None,
            "venue_update_ms": None,
            "snapshot_age_ms": "UNKNOWN",
            "snapshot_freshness_status": "UNAVAILABLE",
            "position_mode": "UNKNOWN",
            "multi_assets_margin": None,
        }
        portfolio_metrics = {
            "total_margin_balance_usdt": "UNKNOWN",
            "available_balance_usdt": "UNKNOWN",
            "credit_wallet_balance_usdt": "UNKNOWN",
            "total_gross_notional_usdt": "UNKNOWN",
            "total_net_notional_usdt": "UNKNOWN",
            "radar_universe_gross_notional_usdt": "UNKNOWN",
            "non_radar_gross_notional_usdt": "UNKNOWN",
            "effective_account_leverage": "UNKNOWN",
            "margin_ratio": "UNKNOWN",
            "open_leg_count": 0,
            "open_symbol_count": 0,
            "notional_incomplete": True,
        }
        symbol_exposure = {
            "symbol": card["symbol"],
            "existing_legs": [],
            "symbol_gross_notional_usdt": "UNKNOWN",
            "alignment_status": "FLAT" if plan_direction is not None else "NO_PLAN_DIRECTION",
        }
        assessments: list[dict[str, Any]] = []
        unprotected: list[dict[str, Any]] = []
        blocking_reasons: list[str] = []
        warnings: list[str] = ["ACCOUNT_SNAPSHOT_UNAVAILABLE"]
        margin_balance = None
    else:
        account_snapshot_anchor = {
            "snapshot_id": valid_snapshot["snapshot_id"],
            "source_lane": valid_snapshot["provenance"]["source_lane"],
            "evidence_tag": valid_snapshot["provenance"]["evidence_tag"],
            "captured_local_ms": valid_snapshot["captured_local_ms"],
            "venue_update_ms": valid_snapshot["venue_update_ms"],
            "snapshot_age_ms": age_ms,
            "snapshot_freshness_status": freshness_status,
            "position_mode": valid_snapshot["account_modes"]["position_mode"],
            "multi_assets_margin": valid_snapshot["account_modes"]["multi_assets_margin"],
        }
        diag = _evaluate_snapshot_diagnostics(
            valid_snapshot, valid_policy, include_stray_advisory=False
        )
        margin_balance = diag["margin_balance"]
        portfolio_metrics = diag["portfolio_metrics"]
        assessments = diag["position_stop_assessments"]
        unprotected = diag["unprotected_positions"]
        blocking_reasons = list(diag["blocking_reasons"])
        warnings = list(diag["warnings"])

        symbol_exposure = _compute_symbol_exposure(
            card["symbol"], plan_direction, diag["nonzero_legs"]
        )
        # Symbol notional limit.
        if valid_policy["max_symbol_notional_usdt"] is not None:
            sym_cap = Decimal(valid_policy["max_symbol_notional_usdt"])
            sym_gross_str = symbol_exposure["symbol_gross_notional_usdt"]
            if sym_gross_str == "UNKNOWN":
                _dedup_push(warnings, "MISSING_CRITICAL_ACCOUNT_FIELDS")
            elif Decimal(sym_gross_str) > sym_cap:
                _dedup_push(
                    blocking_reasons,
                    f"SYMBOL_NOTIONAL_EXCEEDS_LIMIT:observed={sym_gross_str},limit={dec_str(sym_cap)}",
                )

        # Symbol exposure policy / warning.
        alignment = symbol_exposure["alignment_status"]
        if alignment == "SAME_DIRECTION_EXISTING":
            if valid_policy["allow_adding_to_existing_symbol"] is False:
                _dedup_push(blocking_reasons, "ADDING_TO_EXISTING_SYMBOL_DISALLOWED")
            else:
                _dedup_push(warnings, "SAME_SYMBOL_EXISTING_EXPOSURE")
        elif alignment in {"OPPOSITE_DIRECTION_CONFLICT", "HEDGE_BOTH_SIDES_OPEN"}:
            if valid_policy["allow_opposite_direction_hedge"] is False:
                _dedup_push(blocking_reasons, "OPPOSITE_DIRECTION_CONFLICT")
            else:
                _dedup_push(warnings, alignment)
        elif alignment == "NO_PLAN_DIRECTION" and symbol_exposure["existing_legs"]:
            if valid_policy["allow_adding_to_existing_symbol"] is False:
                _dedup_push(blocking_reasons, "ADDING_TO_EXISTING_SYMBOL_DISALLOWED")
            else:
                _dedup_push(warnings, "SAME_SYMBOL_EXISTING_EXPOSURE")

    passive_plan = _compute_passive_plan_reference(
        card, plan_direction, valid_policy, margin_balance
    )

    # Exact top-down 7-state suitability_status precedence.
    if card["market_status"] != "EXECUTABLE":
        suitability_status = "NOT_APPLICABLE_MARKET_NOT_EXECUTABLE"
        passive_plan = None
    elif valid_snapshot is None:
        suitability_status = "ACCOUNT_UNAVAILABLE"
    elif freshness_status in {
        "UNKNOWN_MISSING_VENUE_TIMESTAMP",
        "UNKNOWN_CLOCK_SKEW",
        "STALE_EXCEEDS_CONFIGURED_THRESHOLD",
    }:
        suitability_status = "ACCOUNT_STALE"
    elif blocking_reasons:
        suitability_status = "BLOCKED_BY_ACCOUNT_POLICY"
    elif warnings:
        suitability_status = "CAUTION_EXISTING_EXPOSURE"
    elif limits_coverage != "COMPLETE":
        suitability_status = "LIMITS_UNCONFIGURED_UNKNOWN"
    else:
        suitability_status = "SUITABLE_WITH_CONFIGURED_LIMITS"

    body = {
        "schema": ACCOUNT_OVERLAY_SCHEMA,
        "query_now_ms": query_now_ms,
        "market_card_anchor": market_card_anchor,
        "account_snapshot_anchor": account_snapshot_anchor,
        "policy_source": valid_policy["policy_source"],
        "stop_protection_policy_enforced": enforced_stop,
        "suitability_status": suitability_status,
        "limits_coverage": limits_coverage,
        "unconfigured_limits": unconfigured_limits,
        "blocking_reasons": blocking_reasons,
        "warnings": warnings,
        "portfolio_metrics": portfolio_metrics,
        "symbol_exposure": symbol_exposure,
        "position_stop_assessments": assessments,
        "unprotected_positions": unprotected,
        "passive_plan_reference": passive_plan,
        "safety_invariants": {
            "layer3_trade_enabled": False,
            "can_upgrade_market_status": False,
            "manual_verification_required": True,
        },
    }
    return {**body, "overlay_sha256": digest(body)}


def validate_overlay_semantics(
    overlay: dict[str, Any],
    snapshot: dict[str, Any] | None = None,
    *,
    card: dict[str, Any] | None = None,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify overlay invariants and ALWAYS recompute stop semantics from snapshot (S8D-R01)."""
    if type(overlay) is not dict or overlay.get("schema") != ACCOUNT_OVERLAY_SCHEMA:
        raise BridgeError("ACCOUNT_OVERLAY_SEMANTIC_MISMATCH")

    # Verify self-digest.
    claimed_sha = overlay.get("overlay_sha256")
    without_sha = {k: v for k, v in overlay.items() if k != "overlay_sha256"}
    if type(claimed_sha) is not str or digest(without_sha) != claimed_sha:
        raise BridgeError("ACCOUNT_OVERLAY_SEMANTIC_MISMATCH")

    # Verify per-leg stop assessment math internally (rejects false VERIFIED_FULL_STOP_MARKET).
    assessments = overlay.get("position_stop_assessments")
    unprotected = overlay.get("unprotected_positions")
    if type(assessments) is not list or type(unprotected) is not list:
        raise BridgeError("ACCOUNT_OVERLAY_SEMANTIC_MISMATCH")

    expected_unprotected: list[tuple[str, str, str, str]] = []
    for item in assessments:
        if type(item) is not dict:
            raise BridgeError("ACCOUNT_OVERLAY_SEMANTIC_MISMATCH")
        amt, amt_ok = _parse_lenient_decimal(item.get("position_amt"))
        if not amt_ok or amt is None or amt == 0:
            raise BridgeError("ACCOUNT_OVERLAY_SEMANTIC_MISMATCH")
        status = item.get("stop_protection_status")
        qty_val = item.get("verified_stop_market_remaining_qty")
        cand_count = item.get("candidate_order_count")
        if type(cand_count) is not int or cand_count < 0:
            raise BridgeError("ACCOUNT_OVERLAY_SEMANTIC_MISMATCH")
        if status == "VERIFIED_FULL_STOP_MARKET":
            if cand_count < 1:
                raise BridgeError("ACCOUNT_OVERLAY_SEMANTIC_MISMATCH")
            if qty_val != "FULL_CLOSE_POSITION":
                qty_d, qty_ok = _parse_lenient_decimal(qty_val)
                if not qty_ok or qty_d is None or qty_d <= 0 or qty_d < abs(amt):
                    raise BridgeError("ACCOUNT_OVERLAY_SEMANTIC_MISMATCH")
        else:
            expected_unprotected.append(
                (item["symbol"], item["position_side"], item["position_amt"], status)
            )

    actual_unprotected = [
        (u.get("symbol"), u.get("position_side"), u.get("position_amt"), u.get("coverage_status"))
        for u in unprotected
        if type(u) is dict
    ]
    if actual_unprotected != expected_unprotected:
        raise BridgeError("ACCOUNT_OVERLAY_SEMANTIC_MISMATCH")

    # Verify overlay-level status invariants.
    anchor = overlay.get("market_card_anchor") or {}
    suitability = overlay.get("suitability_status")
    if anchor.get("market_status") != "EXECUTABLE" and (
        suitability != "NOT_APPLICABLE_MARKET_NOT_EXECUTABLE"
        or overlay.get("passive_plan_reference") is not None
    ):
        raise BridgeError("ACCOUNT_OVERLAY_SEMANTIC_MISMATCH")
    if (
        anchor.get("market_status") == "EXECUTABLE"
        and overlay.get("stop_protection_policy_enforced") is True
        and unprotected
        and suitability not in {"ACCOUNT_UNAVAILABLE", "ACCOUNT_STALE", "BLOCKED_BY_ACCOUNT_POLICY"}
    ):
        raise BridgeError("ACCOUNT_OVERLAY_SEMANTIC_MISMATCH")
    if suitability == "SUITABLE_WITH_CONFIGURED_LIMITS" and (
        overlay.get("limits_coverage") != "COMPLETE"
        or overlay.get("blocking_reasons")
        or overlay.get("warnings")
        or unprotected
    ):
        raise BridgeError("ACCOUNT_OVERLAY_SEMANTIC_MISMATCH")

    # Mandatory recomputation from raw snapshot (S8D-R01 Condition 5).
    if snapshot is not None:
        valid_snap = validate_account_snapshot(snapshot)
        recomputed_assessments = [
            classify_position_stop(leg, valid_snap["open_orders"])[0]
            for leg in valid_snap["positions"]
            if Decimal(leg["position_amt"]) != 0
        ]
        if assessments != recomputed_assessments:
            raise BridgeError("ACCOUNT_OVERLAY_SEMANTIC_MISMATCH")
        if card is not None:
            recomputed_overlay = compute_account_overlay(
                card, valid_snap, policy, overlay["query_now_ms"]
            )
            if recomputed_overlay != overlay:
                raise BridgeError("ACCOUNT_OVERLAY_SEMANTIC_MISMATCH")

    return overlay
