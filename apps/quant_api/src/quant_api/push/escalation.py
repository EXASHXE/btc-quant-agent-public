"""Android 15 stopped-state missed-receipt escalation and relaunch reconciliation."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..terminal_store import STATES, TerminalStore
from .notifier import opaque

PUSH_ESCALATIONS_TABLE = "push_escalations"
ESCALATION_STATUS_REQUIRED = "MISSED_RECEIPT_ESCALATION_REQUIRED"
ESCALATION_STATUS_RECONCILED = "RECONCILED"
UNATTENDED_FALLBACK_POLICY = "MANUAL_REVIEW"

PUSH_ESCALATIONS_DDL = f"""CREATE TABLE IF NOT EXISTS {PUSH_ESCALATIONS_TABLE} (
    dedupe_key TEXT NOT NULL,
    revision INTEGER NOT NULL,
    severity TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('MISSED_RECEIPT_ESCALATION_REQUIRED','RECONCILED')),
    reason TEXT NOT NULL,
    detected_ms INTEGER NOT NULL,
    escalated_ms INTEGER,
    reconciled_ms INTEGER,
    escalation_count INTEGER NOT NULL DEFAULT 0 CHECK(escalation_count >= 0),
    unattended_policy TEXT NOT NULL DEFAULT 'MANUAL_REVIEW',
    PRIMARY KEY(dedupe_key, revision),
    FOREIGN KEY(dedupe_key, revision) REFERENCES notifications(dedupe_key, revision)
)"""


def ensure_push_escalation_table(store: TerminalStore) -> None:
    """Create the additive push_escalations table in terminal_app.sqlite if absent."""
    with store.write() as db:
        db.execute(PUSH_ESCALATIONS_DDL)


class FileEscalationSink:
    """Bounded offline-safe escalation sink appending sanitized JSONL records to a local file."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def __call__(self, event: dict[str, Any]) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(event, sort_keys=True, separators=(",", ":"), allow_nan=False)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        return True


class StderrEscalationSink:
    """Bounded stderr escalation sink writing sanitized single-line JSON."""

    def __call__(self, event: dict[str, Any]) -> bool:
        line = json.dumps(event, sort_keys=True, separators=(",", ":"), allow_nan=False)
        sys.stderr.write(f"QUANT_PUSH_ESCALATION {line}\n")
        sys.stderr.flush()
        return True


def _load_notifications_and_receipts(
    store: TerminalStore,
) -> tuple[list[tuple[str, int, int, str]], dict[tuple[str, int], dict[str, int]]]:
    with store.read() as db:
        notif_rows = db.execute(
            """SELECT dedupe_key, revision, expiry_ms, severity
               FROM notifications
               ORDER BY expiry_ms DESC, revision DESC"""
        ).fetchall()
        receipt_rows = db.execute(
            "SELECT dedupe_key, revision, state, observed_ms FROM receipts"
        ).fetchall()
    receipt_map: dict[tuple[str, int], dict[str, int]] = {}
    for dkey, rev, state, obs_ms in receipt_rows:
        receipt_map.setdefault((dkey, int(rev)), {})[state] = int(obs_ms)
    return [(r[0], int(r[1]), int(r[2]), r[3]) for r in notif_rows], receipt_map


def evaluate_missed_receipts(
    store: TerminalStore,
    now_ms: int,
    *,
    critical_receipt_sla_sec: int = 60,
    include_opportunities: bool = True,
    opportunity_receipt_sla_sec: int | None = None,
    escalation_sink: Callable[[dict[str, Any]], bool] | None = None,
    max_escalations_per_item: int = 3,
) -> dict[str, Any]:
    """Detect missed DEVICE_RECEIPT notifications (e.g. Android 15 force-stop) and escalate.

    - Any ``CRITICAL`` notification that reached ``PROVIDER_ACK`` (or ``ATTEMPTED``) without a
      ``DEVICE_RECEIPT`` or ``HUMAN_ACTION`` within ``critical_receipt_sla_sec`` is marked
      ``MISSED_RECEIPT_ESCALATION_REQUIRED``.
    - Optionally evaluates ``OPPORTUNITY`` notifications prior to ``T_wait`` (``expiry_ms``),
      marking them ``MISSED_RECEIPT_ESCALATION_REQUIRED`` while keeping unattended opportunities
      strictly in ``MANUAL_REVIEW``.
    - Emits bounded external escalation signals via ``escalation_sink`` (never exceeding
      ``max_escalations_per_item`` per notification).
    - Never fabricates ``DEVICE_RECEIPT``.
    """
    if type(now_ms) is not int or now_ms <= 0:
        raise ValueError("INVALID_TIMESTAMP")
    if type(critical_receipt_sla_sec) is not int or critical_receipt_sla_sec < 1:
        raise ValueError("INVALID_ESCALATION_SLA")
    if type(max_escalations_per_item) is not int or not 1 <= max_escalations_per_item <= 10:
        raise ValueError("INVALID_ESCALATION_BOUND")

    ensure_push_escalation_table(store)
    notif_rows, receipt_map = _load_notifications_and_receipts(store)
    crit_sla_ms = critical_receipt_sla_sec * 1000
    opp_sla_ms = (
        opportunity_receipt_sla_sec * 1000
        if opportunity_receipt_sla_sec is not None
        else crit_sla_ms
    )
    if opp_sla_ms < 1000:
        raise ValueError("INVALID_OPPORTUNITY_ESCALATION_SLA")

    escalated_events: list[dict[str, Any]] = []
    missed_items: list[dict[str, Any]] = []
    resolved_count = 0

    with store.write() as db:
        existing_rows = {
            (r[0], int(r[1])): {
                "status": r[2],
                "detected_ms": int(r[3]),
                "escalated_ms": r[4],
                "reconciled_ms": r[5],
                "escalation_count": int(r[6]),
            }
            for r in db.execute(
                f"""SELECT dedupe_key, revision, status, detected_ms,
                           escalated_ms, reconciled_ms, escalation_count
                    FROM {PUSH_ESCALATIONS_TABLE}"""
            ).fetchall()
        }

        for dkey, rev, expiry_ms, severity in notif_rows:
            obs = receipt_map.get((dkey, rev), {})
            ordered_states = [s for s in STATES if s in obs]
            has_device_or_human = "DEVICE_RECEIPT" in obs or "HUMAN_ACTION" in obs
            prior = existing_rows.get((dkey, rev))

            if has_device_or_human:
                if prior is not None and prior["status"] != ESCALATION_STATUS_RECONCILED:
                    db.execute(
                        f"""UPDATE {PUSH_ESCALATIONS_TABLE}
                            SET status=?, reconciled_ms=coalesce(reconciled_ms, ?)
                            WHERE dedupe_key=? AND revision=?""",
                        (ESCALATION_STATUS_RECONCILED, now_ms, dkey, rev),
                    )
                    resolved_count += 1
                continue

            if severity == "CRITICAL":
                sla_ms = crit_sla_ms
            elif severity == "OPPORTUNITY" and include_opportunities:
                sla_ms = opp_sla_ms
            else:
                continue

            ref_ms = obs.get("PROVIDER_ACK", obs.get("ATTEMPTED"))
            if ref_ms is None:
                continue
            elapsed_ms = now_ms - ref_ms
            if elapsed_ms < sla_ms:
                continue

            latest_state = ordered_states[-1] if ordered_states else "EXPIRED"
            reason = (
                "ANDROID_STOPPED_STATE_OR_MISSING_DEVICE_RECEIPT"
                if "PROVIDER_ACK" in obs
                else "PROVIDER_DELIVERY_UNCONFIRMED"
            )
            prior_count = prior["escalation_count"] if prior is not None else 0
            detected_ms = prior["detected_ms"] if prior is not None else now_ms
            escalated_ms = prior["escalated_ms"] if prior is not None else None
            new_count = prior_count

            emitted_now = False
            if escalation_sink is not None and prior_count < max_escalations_per_item:
                event = {
                    "event_type": ESCALATION_STATUS_REQUIRED,
                    "dedupe_key": dkey,
                    "revision": rev,
                    "severity": severity,
                    "latest_state": latest_state,
                    "reason": reason,
                    "elapsed_ms": elapsed_ms,
                    "sla_ms": sla_ms,
                    "expiry_ms": expiry_ms,
                    "before_t_wait": now_ms < expiry_ms,
                    "unattended_policy": UNATTENDED_FALLBACK_POLICY,
                    "attempt": prior_count + 1,
                    "detected_ms": detected_ms,
                    "observed_ms": now_ms,
                }
                try:
                    sent = bool(escalation_sink(event))
                except (OSError, ValueError, RuntimeError):
                    sent = False
                if sent:
                    new_count = prior_count + 1
                    escalated_ms = now_ms
                    emitted_now = True
                    escalated_events.append(event)

            db.execute(
                f"""INSERT INTO {PUSH_ESCALATIONS_TABLE} (
                      dedupe_key, revision, severity, status, reason,
                      detected_ms, escalated_ms, reconciled_ms, escalation_count, unattended_policy
                    ) VALUES (?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(dedupe_key, revision) DO UPDATE SET
                      status=excluded.status,
                      reason=excluded.reason,
                      escalated_ms=excluded.escalated_ms,
                      escalation_count=excluded.escalation_count,
                      unattended_policy=excluded.unattended_policy""",
                (
                    dkey,
                    rev,
                    severity,
                    ESCALATION_STATUS_REQUIRED,
                    reason,
                    detected_ms,
                    escalated_ms,
                    prior["reconciled_ms"] if prior is not None else None,
                    new_count,
                    UNATTENDED_FALLBACK_POLICY,
                ),
            )

            missed_items.append(
                {
                    "dedupe_key": dkey,
                    "revision": rev,
                    "severity": severity,
                    "status": ESCALATION_STATUS_REQUIRED,
                    "reason": reason,
                    "latest_state": latest_state,
                    "elapsed_ms": elapsed_ms,
                    "sla_ms": sla_ms,
                    "expiry_ms": expiry_ms,
                    "before_t_wait": now_ms < expiry_ms,
                    "unattended_policy": UNATTENDED_FALLBACK_POLICY,
                    "escalation_count": new_count,
                    "emitted_this_cycle": emitted_now,
                }
            )

    return {
        "evaluated_ms": now_ms,
        "critical_receipt_sla_sec": critical_receipt_sla_sec,
        "missed_receipt_count": len(missed_items),
        "critical_missed_count": sum(1 for i in missed_items if i["severity"] == "CRITICAL"),
        "opportunity_manual_review_count": sum(
            1 for i in missed_items if i["severity"] == "OPPORTUNITY"
        ),
        "escalations_emitted": len(escalated_events),
        "resolved_count": resolved_count,
        "items": missed_items,
        "emitted_events": escalated_events,
    }


def escalation_summary(
    store: TerminalStore,
    now_ms: int,
    *,
    critical_receipt_sla_sec: int = 60,
) -> dict[str, Any]:
    """Read-only summary of current missed-receipt escalations (safe for GET routes)."""
    if type(now_ms) is not int or now_ms <= 0:
        raise ValueError("INVALID_TIMESTAMP")
    notif_rows, receipt_map = _load_notifications_and_receipts(store)
    sla_ms = critical_receipt_sla_sec * 1000

    persisted: dict[tuple[str, int], tuple[str, int, int | None, int | None]] = {}
    with store.read() as db:
        has_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (PUSH_ESCALATIONS_TABLE,),
        ).fetchone()
        if has_table is not None:
            for r in db.execute(
                f"""SELECT dedupe_key, revision, status, escalation_count, escalated_ms, reconciled_ms
                    FROM {PUSH_ESCALATIONS_TABLE}"""
            ).fetchall():
                persisted[(r[0], int(r[1]))] = (r[2], int(r[3]), r[4], r[5])

    items: list[dict[str, Any]] = []
    for dkey, rev, expiry_ms, severity in notif_rows:
        obs = receipt_map.get((dkey, rev), {})
        if "DEVICE_RECEIPT" in obs or "HUMAN_ACTION" in obs:
            continue
        if severity not in ("CRITICAL", "OPPORTUNITY"):
            continue
        ref_ms = obs.get("PROVIDER_ACK", obs.get("ATTEMPTED"))
        if ref_ms is None:
            continue
        elapsed_ms = now_ms - ref_ms
        esc_row = persisted.get((dkey, rev))
        if elapsed_ms < sla_ms and esc_row is None:
            continue
        ordered_states = [s for s in STATES if s in obs]
        items.append(
            {
                "dedupe_key": dkey,
                "revision": rev,
                "severity": severity,
                "status": ESCALATION_STATUS_REQUIRED,
                "latest_state": ordered_states[-1] if ordered_states else "EXPIRED",
                "elapsed_ms": elapsed_ms,
                "expiry_ms": expiry_ms,
                "unattended_policy": UNATTENDED_FALLBACK_POLICY,
                "escalation_count": esc_row[1] if esc_row is not None else 0,
                "escalated_ms": esc_row[2] if esc_row is not None else None,
                "reconciled_ms": esc_row[3] if esc_row is not None else None,
            }
        )

    return {
        "evaluated_ms": now_ms,
        "critical_receipt_sla_sec": critical_receipt_sla_sec,
        "missed_receipt_count": len(items),
        "critical_missed_count": sum(1 for i in items if i["severity"] == "CRITICAL"),
        "opportunity_manual_review_count": sum(
            1 for i in items if i["severity"] == "OPPORTUNITY"
        ),
        "items": items,
    }


def reconcile_on_relaunch(
    store: TerminalStore,
    installation_id: str | None,
    now_ms: int,
    *,
    include_expired: bool = False,
    limit: int = 100,
) -> dict[str, Any]:
    """Return unacknowledged notifications missed during Android 15 force-stop.

    Strictly truthful: NEVER fabricates ``DEVICE_RECEIPT``. The relaunched app surfaces these
    missed alerts so the owner can inspect them and submit genuine ``HUMAN_ACTION`` receipts.
    """
    if installation_id is not None:
        opaque(installation_id)
    if type(now_ms) is not int or now_ms <= 0:
        raise ValueError("INVALID_TIMESTAMP")
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("INVALID_RECONCILE_LIMIT")

    ensure_push_escalation_table(store)
    notif_rows, receipt_map = _load_notifications_and_receipts(store)

    esc_map: dict[tuple[str, int], tuple[str, int, int | None]] = {}
    with store.read() as db:
        for r in db.execute(
            f"""SELECT dedupe_key, revision, status, escalation_count, escalated_ms
                FROM {PUSH_ESCALATIONS_TABLE}"""
        ).fetchall():
            esc_map[(r[0], int(r[1]))] = (r[2], int(r[3]), r[4])

    pending: list[dict[str, Any]] = []
    reconciled_keys: list[tuple[str, int]] = []

    for dkey, rev, expiry_ms, severity in notif_rows:
        obs = receipt_map.get((dkey, rev), {})
        if "DEVICE_RECEIPT" in obs or "HUMAN_ACTION" in obs:
            continue
        if not obs:
            continue
        expired = now_ms >= expiry_ms
        # Never hide missed CRITICAL alerts even if their original expiry passed during force-stop.
        if expired and severity != "CRITICAL" and not include_expired:
            continue

        ordered_states = [s for s in STATES if s in obs]
        esc = esc_map.get((dkey, rev))
        item = {
            "dedupe_key": dkey,
            "revision": rev,
            "severity": severity,
            "expiry_ms": expiry_ms,
            "expired": expired,
            "states": ordered_states,
            "latest_state": ordered_states[-1],
            "device_receipt_recorded": False,
            "human_action_recorded": False,
            "escalation_status": esc[0] if esc is not None else None,
            "escalation_count": esc[1] if esc is not None else 0,
            "escalated_ms": esc[2] if esc is not None else None,
            "unattended_policy": (
                UNATTENDED_FALLBACK_POLICY if severity == "OPPORTUNITY" else None
            ),
            "requires_human_review": True,
        }
        pending.append(item)
        if esc is not None:
            reconciled_keys.append((dkey, rev))
        if len(pending) >= limit:
            break

    # Record relaunch visibility timestamp without falsifying DEVICE_RECEIPT or HUMAN_ACTION.
    if reconciled_keys:
        with store.write() as db:
            for dkey, rev in reconciled_keys:
                db.execute(
                    f"""UPDATE {PUSH_ESCALATIONS_TABLE}
                        SET reconciled_ms=?
                        WHERE dedupe_key=? AND revision=?""",
                    (now_ms, dkey, rev),
                )

    return {
        "installation_id": installation_id,
        "reconciled_at_ms": now_ms,
        "fabricated_device_receipt": False,
        "pending_count": len(pending),
        "critical_pending_count": sum(1 for i in pending if i["severity"] == "CRITICAL"),
        "opportunity_manual_review_count": sum(
            1 for i in pending if i["severity"] == "OPPORTUNITY"
        ),
        "pending_notifications": pending,
    }
