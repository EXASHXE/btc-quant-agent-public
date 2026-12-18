"""Grant-bound Layer 2 projection using only verified local snapshot fields."""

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

from ..schemas import amount, envelope
from . import READ_ERRORS, source

STORE = "account_context"


def snapshot_with_digest(config, now_ms):
    if not config.private_approval_sha256:
        return "UNAVAILABLE", None, None, None, None, None
    if not config.private_approval_not_before_ms <= now_ms < config.private_approval_expires_ms:
        return "REVOKED", None, None, None, None, None
    try:
        with source(config, STORE) as db:
            row = db.execute("""SELECT approval_sha256,captured_ms,captured_mono_ms,boot,payload,sha256
                               FROM account_snapshot WHERE id=1 AND length(payload)<=1048576""").fetchone()
            if row is None:
                return "UNAVAILABLE", None, None, None, None, None
            if not hmac.compare_digest(row["approval_sha256"], config.private_approval_sha256):
                return "REVOKED", None, None, None, None, None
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
            if encode(data) != row["payload"] or stamp < config.private_approval_not_before_ms:
                raise ValueError("ACCOUNT_CANONICAL_OR_WINDOW")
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


def risk(config, now_ms):
    state, stamp, _digest, account, positions, orders = snapshot_with_digest(config, now_ms)
    if account is None:
        return envelope(
            [STORE],
            status=state,
            account=None,
            positions=None,
            fixed_r=None,
            account_state="HALTED",
            active_risk_locks=[],
            daily_loss_utilization={"status": "UNAVAILABLE", "used_pct": None, "limit_pct": None},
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
    active_risk_locks = []
    if account_state == "REDUCE_ONLY":
        active_risk_locks.append({"lock_type": "UNPROTECTED_POSITION_GUARD", "scope": "ACCOUNT"})
    return envelope(
        [STORE],
        stamp,
        status=state,
        account_state=account_state,
        active_risk_locks=active_risk_locks,
        daily_loss_utilization={
            "status": "UNAVAILABLE",
            "used_pct": None,
            "limit_pct": None,
        },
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
