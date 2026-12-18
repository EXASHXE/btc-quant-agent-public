"""Read-only Layer 2 account & execution risk projection using verified local stores."""

import hmac
import json
from dataclasses import replace
from decimal import Decimal

from quant_core.account_context import (
    OpenOrdersSnapshotV1,
    _snapshot_pin,
    validate_account_risk_snapshot_v1,
    validate_open_order_snapshot_v1,
    validate_position_snapshot_v1,
)
from quant_core.model import encode
from quant_core.monitoring_contracts import utc_milliseconds, validate_account_context_v1
from quant_core.portfolio_risk import OwnerRiskPolicy
from quant_core.position_guardian import assess_exchange_protection

from ..execution_store import ExecutionReader
from ..schemas import amount, envelope
from . import READ_ERRORS, source

STORE = "account_context"


def snapshot_with_digest(config, now_ms):
    """Read local account_context.sqlite directly whenever present and integrity-valid."""
    try:
        with source(config, STORE) as db:
            row = db.execute(
                """SELECT approval_sha256,captured_ms,captured_mono_ms,boot,payload,sha256
                   FROM account_snapshot WHERE id=1 AND length(payload)<=1048576"""
            ).fetchone()
            if row is None:
                return "UNAVAILABLE", None, None, None, None, None
            if db.execute("PRAGMA user_version").fetchone()[0] == 2:
                capture = db.execute("SELECT status FROM capture_status WHERE id=1").fetchone()
                if capture is None or capture["status"] != "AVAILABLE":
                    return "UNAVAILABLE", None, None, None, None, None
            guard = db.execute(
                "SELECT halt,wall_until_ms,wall_at_ms FROM wire_guard WHERE id=1"
            ).fetchone()
            if (
                guard is None
                or guard["halt"] is not None
                or (guard["wall_until_ms"] is not None and now_ms < guard["wall_until_ms"])
            ):
                return "UNAVAILABLE", None, None, None, None, None
            pin = _snapshot_pin(
                row["approval_sha256"],
                row["captured_ms"],
                row["captured_mono_ms"],
                row["boot"],
                row["payload"],
            )
            if not hmac.compare_digest(pin, row["sha256"]):
                raise ValueError("ACCOUNT_DIGEST")
            stamp = row["captured_ms"]
            snapshot_sha256 = row["sha256"]
            data = json.loads(row["payload"])
            if encode(data) != row["payload"]:
                raise ValueError("ACCOUNT_CANONICAL")
        if set(data) not in (
            {"context", "positions", "risk", "position_snapshots"},
            {"context", "positions", "risk", "position_snapshots", "open_orders"},
        ):
            raise ValueError("ACCOUNT_PAYLOAD_FIELDS")
        context = validate_account_context_v1(data["context"])
        account = validate_account_risk_snapshot_v1(data["risk"])
        if (
            context.as_of_utc != account.captured_utc
            or context.status != account.freshness
            or any(
                getattr(context, k) != getattr(account, k)
                for k in (
                    "gross_exposure_usdt",
                    "net_exposure_usdt",
                    "effective_leverage",
                    "initial_margin_usdt",
                    "available_margin_usdt",
                )
            )
        ):
            raise ValueError("ACCOUNT_CONTEXT_BINDING")
        if len(data["position_snapshots"]) > 2048:
            raise ValueError("ACCOUNT_ROW_LIMIT")
        positions = tuple(validate_position_snapshot_v1(p) for p in data["position_snapshots"])
        if (
            len(positions) != account.open_position_count
            or len({(p.symbol, p.side) for p in positions}) != len(positions)
            or sum((Decimal(p.notional_usdt) for p in positions), Decimal(0))
            != Decimal(account.net_exposure_usdt)
            or sum((abs(Decimal(p.notional_usdt)) for p in positions), Decimal(0))
            != Decimal(account.gross_exposure_usdt)
            or stamp != utc_milliseconds(account.captured_utc)
            or stamp > now_ms
        ):
            raise ValueError("ACCOUNT_SNAPSHOT_BINDING")
        raw_orders = data.get("open_orders")
        orders = None
        if raw_orders is not None:
            if len(raw_orders["orders"]) > 2048:
                raise ValueError("ACCOUNT_ORDER_LIMIT")
            orders = OpenOrdersSnapshotV1(
                captured_utc=raw_orders["captured_utc"],
                normal_orders_status=raw_orders["normal_orders_status"],
                algo_orders_status=raw_orders["algo_orders_status"],
                orders=tuple(validate_open_order_snapshot_v1(o) for o in raw_orders["orders"]),
            )
            if orders.captured_utc != account.captured_utc:
                raise ValueError("ORDER_CLOCK_BINDING")
        status = (
            "STALE"
            if now_ms - stamp > config.account_ttl_ms or account.freshness == "STALE"
            else "AVAILABLE"
        )
        if status == "STALE":
            account = replace(account, freshness="STALE")
        return status, stamp, snapshot_sha256, account, positions, orders
    except READ_ERRORS:
        return "UNAVAILABLE", None, None, None, None, None


def snapshot(config, now_ms):
    state, stamp, _digest, account, positions, orders = snapshot_with_digest(config, now_ms)
    return state, stamp, account, positions, orders


def _derive_account_state(state: str, positions_data: list[dict], statuses: tuple[str, str]) -> str:
    if state in ("UNAVAILABLE", "REVOKED"):
        return "HALTED"
    if state == "STALE":
        return "RECOVERY_REQUIRED"
    if any(p["protection_status"] in ("UNPROTECTED", "PARTIAL_PROTECTION") for p in positions_data):
        return "REDUCE_ONLY"
    if positions_data and any(s != "OK" for s in statuses):
        return "RECOVERY_REQUIRED"
    return "READY"


def _execution_risk_overlay(config) -> dict | None:
    reader = ExecutionReader(config.execution_db)
    return reader.read_worker_state()


def risk(config, now_ms):
    state, stamp, _digest, account, positions, orders = snapshot_with_digest(config, now_ms)
    exec_ws = _execution_risk_overlay(config)
    stores = [STORE] + (["trade_execution"] if exec_ws is not None else [])

    if exec_ws is not None:
        exec_daily = {
            "status": "AVAILABLE",
            "tier": exec_ws["daily_loss_tier"],
            "used_pct": exec_ws["daily_loss_used_pct"],
            "limit_pct": exec_ws["daily_loss_limit_pct"],
            "day_start_nav_usdt": exec_ws["day_start_nav_usdt"],
            "current_nav_usdt": exec_ws["current_nav_usdt"],
            "external_cashflows_today_usdt": exec_ws["external_cashflows_today_usdt"],
        }
        exec_locks = list(exec_ws["active_risk_locks"])
        kill_switch_armed = bool(exec_ws["kill_switch_armed"])
    else:
        exec_daily = {"status": "UNAVAILABLE", "tier": "D0", "used_pct": None, "limit_pct": None}
        exec_locks = []
        kill_switch_armed = False

    if account is None:
        if exec_ws is not None:
            return envelope(
                stores,
                exec_ws["updated_ms"],
                status="AVAILABLE",
                account={
                    "total_equity_usdt": exec_ws["current_nav_usdt"],
                    "available_margin_usdt": exec_ws["cash_usdt"],
                    "gross_exposure_usdt": "0",
                    "net_exposure_usdt": "0",
                    "effective_leverage": "0",
                },
                positions=exec_ws["positions"],
                fixed_r=None,
                account_state=exec_ws["account_state"],
                active_risk_locks=exec_locks,
                sticky_halt_reasons=exec_ws["sticky_halt_reasons"],
                kill_switch_armed=kill_switch_armed,
                daily_loss_utilization=exec_daily,
                trade_mode=exec_ws["trade_mode"],
            )
        return envelope(
            [STORE],
            status=state,
            account=None,
            positions=None,
            fixed_r=None,
            account_state="HALTED",
            active_risk_locks=[],
            sticky_halt_reasons=[],
            kill_switch_armed=False,
            daily_loss_utilization=exec_daily,
            trade_mode=config.trade_mode,
        )

    statuses = (
        orders.source_statuses(now_ms, config.account_ttl_ms)
        if orders
        else ("UNAVAILABLE", "UNAVAILABLE")
    )
    policy = OwnerRiskPolicy()
    data = []
    for pos in positions:
        coverage, matched = assess_exchange_protection(pos, orders, source_statuses=statuses)
        data.append(
            {
                "symbol": pos.symbol,
                "side": pos.side,
                "position_qty": amount(pos.position_qty),
                "entry_price": amount(pos.entry_price),
                "mark_price": amount(pos.mark_price),
                "notional_usdt": amount(pos.notional_usdt),
                "liquidation_price": amount(pos.liquidation_price),
                "unrealized_pnl_usdt": amount(pos.unrealized_pnl_usdt),
                "off_universe": pos.symbol not in config.symbols,
                "protection_status": coverage,
                "protective_orders": [
                    {
                        "category": o.category,
                        "stop_price": amount(o.stop_price),
                        "remaining_qty": amount(o.remaining_qty),
                        "close_position": o.close_position,
                    }
                    for o in matched
                ],
            }
        )
    equity = Decimal(account.total_equity_usdt)
    account_state = _derive_account_state(state, data, statuses)
    active_risk_locks = list(exec_locks)
    if account_state == "REDUCE_ONLY":
        active_risk_locks.append({"lock_type": "UNPROTECTED_POSITION_GUARD", "scope": "ACCOUNT"})
    if exec_ws is not None:
        # Escalate conservatively if execution worker is HALTED / REDUCE_ONLY / RECOVERY_REQUIRED.
        priority = {
            "HALTED": 5,
            "RECOVERY_REQUIRED": 4,
            "REDUCE_ONLY": 3,
            "DEGRADED": 2,
            "ACTIVE": 1,
            "READY": 0,
            "DISABLED": 0,
            "BOOTSTRAP": 1,
            "RECONCILING": 2,
        }
        if priority.get(exec_ws["account_state"], 0) > priority.get(account_state, 0):
            account_state = exec_ws["account_state"]

    return envelope(
        stores,
        stamp,
        status=state,
        account_state=account_state,
        active_risk_locks=active_risk_locks,
        sticky_halt_reasons=exec_ws["sticky_halt_reasons"] if exec_ws else [],
        kill_switch_armed=kill_switch_armed,
        daily_loss_utilization=exec_daily,
        trade_mode=exec_ws["trade_mode"] if exec_ws else config.trade_mode,
        positions=data,
        account={
            key: amount(getattr(account, key))
            for key in (
                "total_equity_usdt",
                "available_margin_usdt",
                "gross_exposure_usdt",
                "net_exposure_usdt",
                "effective_leverage",
            )
        },
        protection_sources={"normal": statuses[0], "algo": statuses[1]},
        fixed_r={
            "profile": policy.risk_profile,
            "per_trade_risk_pct": amount(policy.per_trade_risk_pct),
            "max_portfolio_risk_pct": amount(policy.max_portfolio_risk_pct),
            "per_trade_budget_usdt": amount(equity * policy.per_trade_risk_pct)
            if state == "AVAILABLE"
            else None,
            "portfolio_budget_usdt": amount(equity * policy.max_portfolio_risk_pct)
            if state == "AVAILABLE"
            else None,
            "remaining_portfolio_budget_usdt": None,
            "remaining_budget_status": "REQUIRES_TRADE_PREVIEW",
        },
    )
