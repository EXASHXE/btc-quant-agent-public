"""Independent, explicitly approved Layer 2 Guardian cadence."""

import argparse
import hashlib
import json
import sqlite3
import ssl
from pathlib import Path
from types import SimpleNamespace

from cadence_policy import TickLedger, guardian_tick

from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.feishu_sender import FeishuSender
from quant_agent_bridge.guardian_incidents import (
    GuardianIncidentLedger,
    sanitized_account_scope_digest,
)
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
    "GUARDIAN_INCIDENT_TRANSITION_REQUIRED",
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


def run_guardian(*, enabled=False, state=None, policy=None, clock=None, authorize=lambda: False, sink=None,
                 enable_incident_lifecycle=False, incident_sink=None, account_scope_digest=None):
    if enabled is not True:
        return {"status": "GUARDIAN_DEFAULT_OFF"}
    if type(enable_incident_lifecycle) is not bool:
        return {"status": "GUARDIAN_BLOCKED", "reason": "GUARDIAN_CONFIG"}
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

    now_ms = clock.sample().wall_ms
    findings = PositionGuardian(universe_symbols=approval.symbols).evaluate(
        now_ms=now_ms, account=snapshot.risk if snapshot else None,
        positions=snapshot.position_snapshots if snapshot else (), open_orders=orders,
    )
    deliveries = []
    if enable_incident_lifecycle:
        scope = (
            sanitized_account_scope_digest(account_scope_digest)
            if account_scope_digest is not None
            else sanitized_account_scope_digest(f"layer2:{getattr(approval, 'approval_id', 'default')}")
        )
        incident_ledger = GuardianIncidentLedger(state)
        transitions = incident_ledger.ingest_report(findings, account_scope_digest=scope, now_ms=now_ms)
        for tr in transitions:
            if not tr.should_notify:
                deliveries.append({
                    "incident_id": tr.incident.incident_id,
                    "alert_id": tr.alert.alert_id if tr.alert else tr.incident.last_alert_id,
                    "action": tr.action,
                    "status": "SUPPRESSED_ACTIVE_DEDUP",
                    "delivery_status": "NOT_NEEDED",
                })
                continue
            outcome = {
                "incident_id": tr.incident.incident_id,
                "alert_id": tr.alert.alert_id if tr.alert else tr.incident.last_alert_id,
                "action": tr.action,
                "trigger_reason": tr.notify_reason,
                "status": "NOT_SENT",
                "delivery_status": "NOT_SENT",
            }
            try:
                if current_authority() and (incident_sink is not None or (sink is not None and tr.alert is not None)):
                    def _dispatch(transition, nkey):
                        if incident_sink is not None:
                            return incident_sink(transition, nkey, authorized=current_authority)
                        return sink(transition.alert, authorized=current_authority)
                    dispatched = incident_ledger.dispatch_notification(tr, sender=_dispatch, now_ms=now_ms)
                    outcome = {
                        "alert_id": tr.alert.alert_id if tr.alert else tr.incident.last_alert_id,
                        "action": tr.action,
                        **dispatched,
                    }
            except (OSError, ValueError, sqlite3.Error) as exc:
                error_code, error_class = _delivery_error(exc)
                outcome.update(delivery_error_code=error_code, delivery_error_class=error_class)
            deliveries.append(outcome)
        result = {"status": status, "guardian": findings.to_json_object(), "delivery": deliveries,
                  "incident_transitions": len(transitions)}
        return result | {"reason": reason} if reason is not None else result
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
        optional = " enable_incident_lifecycle" if "enable_incident_lifecycle" in config else ""
        fields(config, "enabled state layer2 feishu_config_path feishu_config_sha256 receive_id" + optional, "GUARDIAN_CONFIG")
        enable_lifecycle = config.get("enable_incident_lifecycle", False)
        require(type(enable_lifecycle) is bool, "GUARDIAN_CONFIG")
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

        def incident_sink(transition, notification_key, *, authorized):
            return sender.send_guardian_incident_transition(
                transition,
                notification_key,
                expected_receive_id=config["receive_id"],
                expected_config_sha256=config["feishu_config_sha256"],
                authorized=authorized,
                clock_ms=lambda: clock.sample().wall_ms,
            )

        result = run_guardian(enabled=True, state=state, policy=policy, clock=clock,
                              authorize=authorized, sink=sink, enable_incident_lifecycle=enable_lifecycle,
                              incident_sink=incident_sink)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(json.dumps({"status": "GUARDIAN_BLOCKED", "reason": getattr(exc, "code", type(exc).__name__)}))
        return 1
    # Keep account and position detail out of the service journal.
    result.pop("guardian", None)
    print(json.dumps(result, sort_keys=True))
    return int(result["status"] not in ("GUARDIAN_CHECKED", "ALREADY_PROCESSED", "GUARDIAN_OUTSIDE_TICK")
               or any(item["delivery_status"] not in ("SENT", "NOT_NEEDED") for item in result.get("delivery", ())))


if __name__ == "__main__":
    raise SystemExit(main())
