"""Independent, explicitly approved Layer 2 Guardian cadence."""

import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import ssl
from types import SimpleNamespace

from cadence_policy import TickLedger, guardian_tick
from quant_agent_bridge.facade import BridgeError
from quant_agent_bridge.feishu_sender import FeishuSender
from quant_core.account_context import capture_guardian_context
from quant_core.position_guardian import PositionGuardian
from quant_transport.clock import SystemClock
from quant_transport.http_entity import json_body
from quant_transport.layer2 import FETCH_ORDER, OPEN_ORDER_FETCH_ORDER, Layer2Policy
from quant_transport.layer2_store import Layer2Store
from quant_transport.routes import require
from quant_transport.scope import absolute_path, fields, protected_file

MAX_GETS_PER_CYCLE = 2 + len(FETCH_ORDER) + len(OPEN_ORDER_FETCH_ORDER)

_DELIVERY_BRIDGE_CODES = (
    "CRITICAL_GUARDIAN_ALERT_REQUIRED", "FEISHU_CONFIG_BINDING_CHANGED", "FEISHU_CONFIG_BINDING_INVALID",
    "FEISHU_CONFIG_INVALID", "FEISHU_CONFIG_PERMISSIONS", "FEISHU_CONFIG_UNAVAILABLE",
    "FEISHU_DESTINATION_MISMATCH", "FEISHU_TOKEN_FAILED", "GUARDIAN_DELIVERY_NOT_AUTHORIZED",
    "OUTBOX_WRONG_SCHEMA", "OUTBOX_ATTEMPT_NOT_OPEN", "OUTBOX_ACK_INVALID",
)


def _delivery_error(exc):
    if isinstance(exc, BridgeError):
        code = exc.code if exc.code in _DELIVERY_BRIDGE_CODES else "DELIVERY_BRIDGE_ERROR"
        return code, "BridgeError"
    if isinstance(exc, sqlite3.Error):
        return "DELIVERY_STORAGE_ERROR", "OperationalError" if isinstance(exc, sqlite3.OperationalError) else "Error"
    if isinstance(exc, TimeoutError):
        return "DELIVERY_TIMEOUT", "TimeoutError"
    if isinstance(exc, ssl.SSLError):
        return "DELIVERY_TLS_ERROR", "SSLError"
    if isinstance(exc, OSError):
        return "DELIVERY_IO_ERROR", "OSError"
    return "DELIVERY_VALIDATION_ERROR", "ValueError"


def run_guardian(*, enabled=False, state=None, policy=None, clock=None, authorize=lambda: False, sink=None):
    if enabled is not True:
        return {"status": "GUARDIAN_DEFAULT_OFF"}
    clock = SystemClock() if clock is None else clock
    stamp = clock.sample()
    tick = guardian_tick(stamp.wall_ms)
    if tick is None:
        return {"status": "GUARDIAN_OUTSIDE_TICK"}
    if authorize() is not True:
        return {"status": "GUARDIAN_NOT_AUTHORIZED"}
    state = Path(state)
    try:
        approval = policy.require_approval(stamp.wall_ms)
        ledger = TickLedger(state / "guardian_ticks.sqlite")
        reserved = ledger.reserve(tick, {"requests": MAX_GETS_PER_CYCLE, "weight": 0},
                                  (1440, 1440 * MAX_GETS_PER_CYCLE, 0))
        if reserved != "RESERVED":
            return {"status": reserved}
    except (OSError, ValueError, sqlite3.Error) as exc:
        return {"status": "GUARDIAN_BLOCKED", "reason": getattr(exc, "code", type(exc).__name__)}
    if authorize() is not True:
        return {"status": "GUARDIAN_NOT_AUTHORIZED"}
    status, reason = "GUARDIAN_CHECKED", None
    try:
        snapshot, orders = capture_guardian_context(
            policy, Layer2Store(state / "account_context.sqlite"), approval, clock=clock,
        )
    except (OSError, ValueError, sqlite3.Error) as exc:
        snapshot, orders = None, None
        status, reason = "GUARDIAN_ACCOUNT_UNAVAILABLE", getattr(exc, "code", type(exc).__name__)

    def current_authority():
        return authorize() is True and policy.require_approval(clock.sample().wall_ms) == approval

    findings = PositionGuardian(universe_symbols=approval.symbols).evaluate(
        now_ms=clock.sample().wall_ms, account=snapshot.risk if snapshot else None,
        positions=snapshot.position_snapshots if snapshot else (), open_orders=orders,
    )
    deliveries = []
    for alert in findings.alerts:
        if alert.severity != "CRITICAL":
            continue
        outcome = {"alert_id": alert.alert_id, "status": "NOT_SENT", "delivery_status": "NOT_SENT"}
        try:
            if sink is not None and current_authority():
                outcome = sink(alert, authorized=current_authority)
        except (OSError, ValueError, sqlite3.Error) as exc:
            error_code, error_class = _delivery_error(exc)
            outcome.update(delivery_error_code=error_code, delivery_error_class=error_class)
        deliveries.append(outcome)
    result = {"status": status, "guardian": findings.to_json_object(), "delivery": deliveries}
    return result | {"reason": reason} if reason is not None else result


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    config_path = absolute_path(str(args.config))
    try:
        raw = protected_file(config_path)
        config = json_body(raw)
        require(type(config) is dict and type(config.get("enabled")) is bool, "GUARDIAN_CONFIG")
        if not config["enabled"]:
            print(json.dumps(run_guardian()))
            return 0
        fields(config, "enabled state layer2 feishu_config_path feishu_config_sha256 receive_id", "GUARDIAN_CONFIG")
        state = absolute_path(config["state"])
        feishu_config = absolute_path(config["feishu_config_path"])
        policy = Layer2Policy.parse(config["layer2"])
        require(policy.enabled, "GUARDIAN_LAYER2_DISABLED")
        clock = SystemClock()
        sender = FeishuSender(SimpleNamespace(state=state), config_path=feishu_config)
        pin = hashlib.sha256(raw).digest()

        def authorized():
            return hashlib.sha256(protected_file(config_path)).digest() == pin

        def sink(alert, *, authorized):
            return sender.send_guardian_alert(
                alert, expected_receive_id=config["receive_id"], expected_config_sha256=config["feishu_config_sha256"],
                authorized=authorized, clock_ms=lambda: clock.sample().wall_ms,
            )

        result = run_guardian(enabled=True, state=state, policy=policy, clock=clock,
                              authorize=authorized, sink=sink)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({"status": "GUARDIAN_BLOCKED", "reason": getattr(exc, "code", type(exc).__name__)}))
        return 1
    # Keep account and position detail out of the service journal.
    result.pop("guardian", None)
    print(json.dumps(result, sort_keys=True))
    return int(result["status"] not in ("GUARDIAN_CHECKED", "ALREADY_PROCESSED", "GUARDIAN_OUTSIDE_TICK")
               or any(item["delivery_status"] != "SENT" for item in result.get("delivery", ())))


if __name__ == "__main__":
    raise SystemExit(main())
