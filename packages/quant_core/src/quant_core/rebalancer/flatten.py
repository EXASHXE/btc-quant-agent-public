"""Pure-stdlib REDUCE_ONLY flatten-all procedure with F5 post-exit verification."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from types import MappingProxyType
from typing import Any

from ..execution_kernel import ONE, ZERO, IntentKind, exact_decimal
from ..strategy_contracts import require_exact_int
from ..strategy_v2 import format_canonical_decimal, parse_strict_decimal
from .models import (
    FlattenResult,
    FlattenSymbolStatus,
    ProtectiveStopAction,
    RebalanceOrderRecord,
)


@exact_decimal
def flatten_all_positions(
    rebalancer: Any,
    *,
    now_ms: int,
    marks: Mapping[str, Decimal | str | int] | None = None,
) -> FlattenResult:
    """Close all open portfolio positions via REDUCE_ONLY FLATTEN with honest F5 verification."""
    require_exact_int(now_ms, "now_ms", minimum=1)
    resolved_marks: dict[str, Decimal] = dict(rebalancer.engine.last_marks)
    resolved_marks.update(rebalancer.latest_marks)
    if marks is not None:
        for sym, px in marks.items():
            parsed = parse_strict_decimal(px, f"marks[{sym}]", positive=True)
            assert parsed is not None
            resolved_marks[sym] = parsed

    flattened: list[str] = []
    executed_orders: list[RebalanceOrderRecord] = []
    stop_actions: list[ProtectiveStopAction] = []
    faults: list[dict[str, Any]] = []
    symbol_statuses: dict[str, FlattenSymbolStatus] = {}

    rebalancer._retry_pending_cancel_stops(now_ms=now_ms, stop_actions=stop_actions)

    for sym, qty in sorted(rebalancer.engine.positions.items()):
        if qty == ZERO:
            continue
        eff = rebalancer.filter_resolver(sym, now_ms)
        if eff is None:
            # F5: Never silently skip! Record blocking fault & preserve existing protection.
            faults.append(
                {
                    "severity": "ERROR",
                    "code": "FILTER_UNAVAILABLE_EXIT_BLOCKED",
                    "symbol": sym,
                    "remaining_qty": format_canonical_decimal(qty),
                    "detail": "filter_resolver returned None during flatten_all",
                }
            )
            symbol_statuses[sym] = FlattenSymbolStatus(
                symbol=sym,
                status="FILTER_UNAVAILABLE_EXIT_BLOCKED",
                initial_qty=qty,
                remaining_qty=qty,
                open_exit_order_ids=rebalancer._open_exit_order_ids(sym),
                detail="FILTER_UNAVAILABLE_EXIT_BLOCKED",
            )
            continue
        ref_px = resolved_marks.get(sym)
        if ref_px is None or ref_px <= ZERO:
            faults.append(
                {
                    "severity": "ERROR",
                    "code": "MARK_UNAVAILABLE_EXIT_BLOCKED",
                    "symbol": sym,
                    "remaining_qty": format_canonical_decimal(qty),
                    "detail": "missing positive mark price during flatten_all",
                }
            )
            symbol_statuses[sym] = FlattenSymbolStatus(
                symbol=sym,
                status="MARK_UNAVAILABLE_EXIT_BLOCKED",
                initial_qty=qty,
                remaining_qty=qty,
                open_exit_order_ids=rebalancer._open_exit_order_ids(sym),
                detail="MARK_UNAVAILABLE_EXIT_BLOCKED",
            )
            continue

        exit_side = -1 if qty > ZERO else 1
        _ok, _, _, _, intent_id = rebalancer._execute_order(
            phase="FLATTEN",
            symbol=sym,
            side=exit_side,
            intent_kind=IntentKind.FLATTEN,
            qty=abs(qty),
            ref_px=ref_px,
            stop_px=ZERO,
            eff=eff,
            marks=resolved_marks,
            now_ms=now_ms,
            signal_tag=f"flatten:{now_ms}",
            executed_orders=executed_orders,
        )

        # F5: Verify ACTUAL position == ZERO AND zero open/pending exit orders before FLATTENED!
        rem_pos = rebalancer.engine.positions.get(sym, ZERO)
        open_exits = rebalancer._open_exit_order_ids(sym)
        if rem_pos == ZERO and not open_exits:
            flattened.append(sym)
            rebalancer._sync_protective_stop(
                symbol=sym,
                ref_px=ref_px,
                eff=eff,
                stop_px=ZERO,
                marks=resolved_marks,
                now_ms=now_ms,
                signal_tag=f"flatten:{now_ms}",
                stop_actions=stop_actions,
                parent_intent_id=intent_id,
                executed_orders=executed_orders,
                faults=faults,
            )
            symbol_statuses[sym] = FlattenSymbolStatus(
                symbol=sym,
                status="FLATTENED",
                initial_qty=qty,
                remaining_qty=ZERO,
                open_exit_order_ids=(),
                detail="VERIFIED_FLAT",
            )
        else:
            if rem_pos != ZERO:
                # Preserve/resize protective stop covering residual abs(rem_pos).
                rem_side = 1 if rem_pos > ZERO else -1
                cur_nav = rebalancer.engine.marked_nav(resolved_marks)
                leg_lev = (abs(rem_pos) * ref_px / cur_nav) if cur_nav > ZERO else ONE
                old_cid = rebalancer._active_stop_order_id(sym)
                old_stop = rebalancer.engine.orders[old_cid].stop_px if old_cid else None
                new_stop = rebalancer._compute_target_stop(
                    symbol=sym,
                    side=rem_side,
                    ref_px=ref_px,
                    eff=eff,
                    atr_24h=None,
                    leverage=max(ONE, leg_lev),
                    decision_stop=None,
                    existing_stop=old_stop,
                )
                rebalancer._sync_protective_stop(
                    symbol=sym,
                    ref_px=ref_px,
                    eff=eff,
                    stop_px=new_stop,
                    marks=resolved_marks,
                    now_ms=now_ms,
                    signal_tag=f"flatten:{now_ms}",
                    stop_actions=stop_actions,
                    parent_intent_id=intent_id,
                    executed_orders=executed_orders,
                    faults=faults,
                    allow_recovery=False,
                )
            status_label = (
                "PARTIAL_EXIT"
                if (rem_pos != ZERO and abs(rem_pos) < abs(qty))
                else "FLATTEN_INCOMPLETE"
            )
            faults.append(
                {
                    "severity": "ERROR",
                    "code": "FLATTEN_INCOMPLETE",
                    "status": status_label,
                    "symbol": sym,
                    "initial_qty": format_canonical_decimal(qty),
                    "remaining_qty": format_canonical_decimal(rem_pos),
                    "open_exit_order_ids": list(open_exits),
                }
            )
            symbol_statuses[sym] = FlattenSymbolStatus(
                symbol=sym,
                status=status_label,
                initial_qty=qty,
                remaining_qty=rem_pos,
                open_exit_order_ids=open_exits,
                detail="FLATTEN_INCOMPLETE",
            )

    outstanding = {s: q for s, q in sorted(rebalancer.engine.positions.items()) if q != ZERO}
    all_flat = (
        len(outstanding) == 0
        and len(faults) == 0
        and all(st.status == "FLATTENED" for st in symbol_statuses.values())
    )
    return FlattenResult(
        flattened_symbols=tuple(flattened),
        all_flattened=all_flat,
        outstanding_positions=MappingProxyType(outstanding),
        symbol_statuses=MappingProxyType(symbol_statuses),
        faults=tuple(faults),
        executed_orders=tuple(executed_orders),
        protective_stop_actions=tuple(stop_actions),
        pending_cancel_stop_ids=rebalancer._pending_cancel_snapshot(),
    )
