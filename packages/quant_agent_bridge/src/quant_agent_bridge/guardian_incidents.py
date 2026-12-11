"""Persistent Position Guardian incident lifecycle and idempotent deterministic notifications.

Implemented in quant_agent_bridge without modifying frozen quant_core.position_guardian
or quant_core.event_bus. Separates incident state from notification delivery state,
prevents tick-to-tick alert flooding while preserving immediate critical bypass,
escalation, material worsening, finite reminders, fresh-only recovery, and reopen.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

from quant_core.model import digest
from quant_core.monitoring_contracts import utc_milliseconds
from quant_core.position_guardian import (
    DELIVERY_LABEL_NO_LLM,
    GuardianAlertV1,
    GuardianReportV1,
    PositionStatusV1,
)
from quant_transport.budget import secure_database
from quant_transport.sqlite_util import (
    WORKSPACE_DOMAIN_APP_ID,
    WORKSPACE_DOMAIN_DB,
    WORKSPACE_DOMAIN_USER_VERSION,
    ensure_domain_schema,
    open_readonly_sqlite,
    open_rw_sqlite,
    sqlite_table_exists,
)

from ._primitives import (
    BridgeError,
    positive_timestamp,
    sha256_text,
)

LOG = logging.getLogger(__name__)

GUARDIAN_INCIDENTS_DB = "guardian_incidents.sqlite"
GUARDIAN_INCIDENTS_APP_ID = 0x5147494E  # 'QGIN'
GUARDIAN_INCIDENTS_USER_VERSION = 1

INCIDENT_STATES = frozenset({"ACTIVE", "OBSERVATION_GAP", "RECOVERED", "REOPENED"})
OPEN_INCIDENT_STATES = frozenset({"ACTIVE", "OBSERVATION_GAP", "REOPENED"})
INCIDENT_NOTIFY_REASONS = frozenset({
    "INITIAL_CRITICAL",
    "ESCALATION",
    "MATERIAL_WORSENING",
    "REMINDER",
    "RECOVERY",
    "REOPENED",
})
SEVERITY_RANK = {"WARNING": 1, "HIGH": 2, "CRITICAL": 3}
PROTECTION_RISK_RANK = {
    "EXCHANGE_PROTECTED": 0,
    "PARTIAL_PROTECTION": 1,
    "PROTECTION_UNKNOWN": 2,
    "UNKNOWN": 2,
    "UNPROTECTED": 3,
}
STOP_ORDER_DEPENDENT_ALERTS = frozenset({
    "MISSING_PROTECTIVE_STOP",
    "PROTECTION_MISMATCH",
    "PROTECTION_UNKNOWN",
    "STOP_LOSS_PROXIMITY",
})
DEFAULT_REMINDER_INTERVAL_MS = 900_000  # 15 minutes
DEFAULT_MAX_REMINDERS = 4
DEFAULT_WORSENING_DELTA_PCT = Decimal("0.005")  # 0.5% closer to stop/liquidation
DEFAULT_RETENTION_MS = 30 * 86_400_000  # 30 days

_MESSAGE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,200}")
_FORBIDDEN_PII_PATTERNS = (
    re.compile(r"(?i)(?:api[_-]?key|secret|bearer\s+|\bsk-[a-z0-9]{6,}|\bcli_[a-z0-9]{6,}|\bt-[a-z0-9]{8,})"),
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
)

INCIDENTS_SCHEMA_V1 = (
    """CREATE TABLE IF NOT EXISTS guardian_incidents (
        incident_id TEXT PRIMARY KEY,
        fingerprint TEXT NOT NULL,
        episode_seq INTEGER NOT NULL CHECK(episode_seq >= 1),
        account_scope_digest TEXT NOT NULL,
        symbol TEXT NOT NULL,
        position_side TEXT NOT NULL CHECK(position_side IN ('BOTH','LONG','SHORT','NONE')),
        direction TEXT NOT NULL CHECK(direction IN ('LONG','SHORT','NONE')),
        alert_type TEXT NOT NULL,
        source_position_key TEXT NOT NULL,
        is_off_universe INTEGER NOT NULL CHECK(is_off_universe IN (0, 1)),
        first_seen_ms INTEGER NOT NULL CHECK(first_seen_ms > 0),
        last_seen_ms INTEGER NOT NULL CHECK(last_seen_ms >= first_seen_ms),
        occurrence_count INTEGER NOT NULL CHECK(occurrence_count >= 1),
        current_severity TEXT NOT NULL CHECK(current_severity IN ('WARNING','HIGH','CRITICAL')),
        max_severity TEXT NOT NULL CHECK(max_severity IN ('WARNING','HIGH','CRITICAL')),
        state TEXT NOT NULL CHECK(state IN ('ACTIVE','OBSERVATION_GAP','RECOVERED','REOPENED')),
        last_notified_ms INTEGER,
        next_reminder_ms INTEGER,
        reminder_count INTEGER NOT NULL DEFAULT 0 CHECK(reminder_count >= 0),
        recovered_ms INTEGER,
        reopened_ms INTEGER,
        evidence_freshness TEXT NOT NULL,
        last_protection_status TEXT NOT NULL,
        last_distance_to_stop_pct TEXT,
        last_distance_to_liquidation_pct TEXT,
        last_alert_id TEXT NOT NULL,
        reopened_from_incident_id TEXT,
        UNIQUE(fingerprint, episode_seq)
    ) WITHOUT ROWID""",
    "CREATE INDEX IF NOT EXISTS guardian_incidents_fp_seq ON guardian_incidents(fingerprint, episode_seq DESC)",
    "CREATE INDEX IF NOT EXISTS guardian_incidents_state ON guardian_incidents(state, last_seen_ms DESC)",
    """CREATE TABLE IF NOT EXISTS guardian_incident_notifications (
        seq INTEGER PRIMARY KEY,
        notification_key TEXT NOT NULL,
        incident_id TEXT NOT NULL REFERENCES guardian_incidents(incident_id),
        trigger_reason TEXT NOT NULL CHECK(trigger_reason IN (
            'INITIAL_CRITICAL','ESCALATION','MATERIAL_WORSENING','REMINDER','RECOVERY','REOPENED'
        )),
        delivery_label TEXT NOT NULL CHECK(delivery_label = 'DETERMINISTIC_ALERT_NO_LLM'),
        bypass_llm INTEGER NOT NULL CHECK(bypass_llm = 1),
        state TEXT NOT NULL CHECK(state IN ('ATTEMPTED','PROVIDER_ACK','FAILED','UNKNOWN_DELIVERY')),
        time_ms INTEGER NOT NULL CHECK(time_ms > 0),
        message_id TEXT,
        UNIQUE(notification_key, state),
        CHECK ((state = 'PROVIDER_ACK') = (message_id IS NOT NULL))
    )""",
    "CREATE INDEX IF NOT EXISTS guardian_notifications_incident ON guardian_incident_notifications(incident_id, seq DESC)",
)
INCIDENTS_TRIGGERS_V1 = tuple(
    f"CREATE TRIGGER IF NOT EXISTS no_{op.lower()}_guardian_notifications "
    f"BEFORE {op} ON guardian_incident_notifications "
    "BEGIN SELECT RAISE(ABORT,'GUARDIAN_NOTIFICATIONS_APPEND_ONLY'); END"
    for op in ("UPDATE", "DELETE")
)


def sanitized_account_scope_digest(scope_identifier: str) -> str:
    """Return a non-reversible SHA-256 account-scope digest; reject secret/email strings."""
    if type(scope_identifier) is not str or not 1 <= len(scope_identifier) <= 256:
        raise BridgeError("GUARDIAN_ACCOUNT_SCOPE_INVALID")
    if sha256_text(scope_identifier):
        return scope_identifier
    for pattern in _FORBIDDEN_PII_PATTERNS:
        if pattern.search(scope_identifier):
            raise BridgeError("GUARDIAN_PRIVATE_IDENTIFIER_FORBIDDEN")
    return digest(["QUANT_GUARDIAN_ACCOUNT_SCOPE_V1", scope_identifier])


def _parse_dec_or_none(raw: str | None) -> Decimal | None:
    if raw is None or type(raw) is not str:
        return None
    try:
        val = Decimal(raw)
    except InvalidOperation:
        return None
    return val if val.is_finite() else None


@dataclass(frozen=True, slots=True)
class GuardianIncidentPolicy:
    """Finite deterministic policy for Guardian incident deduplication, escalation, and reminders."""

    reminder_interval_ms: int = DEFAULT_REMINDER_INTERVAL_MS
    max_reminders: int = DEFAULT_MAX_REMINDERS
    worsening_delta_pct: Decimal = DEFAULT_WORSENING_DELTA_PCT
    retention_ms: int = DEFAULT_RETENTION_MS

    def __post_init__(self):
        if (type(self.reminder_interval_ms) is not int or not 60_000 <= self.reminder_interval_ms <= 86_400_000
                or type(self.max_reminders) is not int or not 0 <= self.max_reminders <= 48
                or type(self.retention_ms) is not int or self.retention_ms < 86_400_000):
            raise BridgeError("GUARDIAN_INCIDENT_POLICY_INVALID")
        if not isinstance(self.worsening_delta_pct, Decimal) or not Decimal("0.0001") <= self.worsening_delta_pct <= Decimal("0.5"):
            raise BridgeError("GUARDIAN_INCIDENT_POLICY_INVALID")


@dataclass(frozen=True, slots=True)
class GuardianIncidentRecord:
    incident_id: str
    fingerprint: str
    episode_seq: int
    account_scope_digest: str
    symbol: str
    position_side: str
    direction: str
    alert_type: str
    source_position_key: str
    is_off_universe: bool
    first_seen_ms: int
    last_seen_ms: int
    occurrence_count: int
    current_severity: str
    max_severity: str
    state: str
    last_notified_ms: int | None
    next_reminder_ms: int | None
    reminder_count: int
    recovered_ms: int | None
    reopened_ms: int | None
    evidence_freshness: str
    last_protection_status: str
    last_distance_to_stop_pct: str | None
    last_distance_to_liquidation_pct: str | None
    last_alert_id: str
    reopened_from_incident_id: str | None


@dataclass(frozen=True, slots=True)
class IncidentObservation:
    """Bound alert observation with explicit stable position identity (when applicable)."""

    alert: GuardianAlertV1
    position_side: Literal["BOTH", "LONG", "SHORT", "NONE"] = "NONE"
    direction: Literal["LONG", "SHORT", "NONE"] = "NONE"
    source_position_key: str = "PORTFOLIO"
    distance_to_stop_pct: str | None = None
    distance_to_liquidation_pct: str | None = None


@dataclass(frozen=True, slots=True)
class IncidentTransition:
    incident: GuardianIncidentRecord
    action: Literal[
        "OPENED", "UPDATED_DEDUP", "ESCALATED", "WORSENED",
        "REMINDER_DUE", "OBSERVATION_GAP", "RECOVERED", "REOPENED",
    ]
    should_notify: bool
    notify_reason: str | None
    alert: GuardianAlertV1 | None = None


def incident_fingerprint(
    *,
    account_scope_digest: str,
    symbol: str | None,
    position_side: str,
    direction: str,
    alert_type: str,
    source_position_key: str,
) -> str:
    """Compute a stable incident fingerprint independent of generated_utc and alert_id."""
    scope = sanitized_account_scope_digest(account_scope_digest)
    sym = symbol or "PORTFOLIO"
    if position_side not in ("BOTH", "LONG", "SHORT", "NONE") or direction not in ("LONG", "SHORT", "NONE"):
        raise BridgeError("GUARDIAN_INCIDENT_IDENTITY_INVALID")
    if type(alert_type) is not str or not alert_type or type(source_position_key) is not str or not source_position_key:
        raise BridgeError("GUARDIAN_INCIDENT_IDENTITY_INVALID")
    for pattern in _FORBIDDEN_PII_PATTERNS:
        if pattern.search(source_position_key):
            raise BridgeError("GUARDIAN_PRIVATE_IDENTIFIER_FORBIDDEN")
    return digest([
        "QUANT_GUARDIAN_INCIDENT_FP_V1",
        scope,
        sym,
        position_side,
        direction,
        alert_type,
        source_position_key,
    ])


def _extract_observations_from_report(
    report: GuardianReportV1,
    *,
    position_identities: dict[tuple[str, str, str], str] | None = None,
) -> tuple[IncidentObservation, ...]:
    """Bind GuardianReportV1 alerts to exact evaluated PositionStatusV1 identities.

    Never merges distinct LONG/SHORT legs or multiple same-symbol positions.
    When an alert cannot be uniquely matched to a single position leg, preserves an
    explicit disambiguator so separate incidents are never over-deduplicated.
    """
    by_symbol: dict[str, list[PositionStatusV1]] = {}
    for pos in report.evaluated_positions:
        by_symbol.setdefault(pos.symbol, []).append(pos)

    id_map = position_identities or {}
    observations: list[IncidentObservation] = []
    seen_leg_usage: dict[tuple[str, str], int] = {}

    for alert in report.alerts:
        if alert.symbol is None:
            observations.append(IncidentObservation(
                alert=alert,
                position_side="NONE",
                direction="NONE",
                source_position_key="PORTFOLIO",
            ))
            continue

        legs = by_symbol.get(alert.symbol, [])
        matched_pos: PositionStatusV1 | None = None
        if len(legs) == 1:
            matched_pos = legs[0]
        elif len(legs) > 1:
            # Disambiguate multi-leg / hedge same-symbol positions deterministically using
            # protection status, liquidation price, and stop signature without over-merging.
            narrowed = [
                leg for leg in legs
                if (leg.protection_status == alert.protection_status or alert.protection_status == "UNKNOWN")
                and (alert.liquidation_price is None or leg.liquidation_price == alert.liquidation_price)
                and (not alert.exchange_observed_stops or leg.exchange_observed_stops == alert.exchange_observed_stops)
            ]
            if len(narrowed) == 1:
                matched_pos = narrowed[0]
            else:
                # Try matching direction hint in deterministic Guardian message (`LONG`/`SHORT`)
                msg_upper = alert.message.upper()
                dir_narrowed = [leg for leg in (narrowed or legs) if f" {leg.direction} " in f" {msg_upper} "]
                if len(dir_narrowed) == 1:
                    matched_pos = dir_narrowed[0]
                elif narrowed:
                    slot_key = (alert.symbol, alert.alert_type)
                    idx = seen_leg_usage.get(slot_key, 0)
                    seen_leg_usage[slot_key] = idx + 1
                    matched_pos = narrowed[idx] if idx < len(narrowed) else None

        if matched_pos is not None:
            key_tuple = (matched_pos.symbol, matched_pos.position_side, matched_pos.direction)
            explicit_id = id_map.get(key_tuple)
            if explicit_id:
                pos_key = f"pos:{explicit_id}"
            elif len(legs) > 1:
                # Multiple same-symbol positions with same side/direction stay distinct via
                # stable leg characteristics (never raw order payloads).
                same_side = [
                    leg for leg in legs
                    if (leg.position_side, leg.direction) == (matched_pos.position_side, matched_pos.direction)
                ]
                if len(same_side) > 1:
                    leg_sig = digest([
                        matched_pos.symbol, matched_pos.position_side, matched_pos.direction,
                        matched_pos.position_qty, matched_pos.liquidation_price,
                    ])[:16]
                    pos_key = f"{matched_pos.position_side}:{matched_pos.direction}:leg-{leg_sig}"
                else:
                    pos_key = f"{matched_pos.position_side}:{matched_pos.direction}"
            else:
                pos_key = f"{matched_pos.position_side}:{matched_pos.direction}"
            observations.append(IncidentObservation(
                alert=alert,
                position_side=matched_pos.position_side,
                direction=matched_pos.direction,
                source_position_key=pos_key,
                distance_to_stop_pct=matched_pos.distance_to_stop_pct,
                distance_to_liquidation_pct=matched_pos.distance_to_liquidation_pct,
            ))
        else:
            # Ambiguous position identity: preserve separate incident rather than over-deduplicate.
            amb_sig = digest([
                alert.symbol, alert.alert_type, alert.protection_status,
                alert.liquidation_price, list(alert.reason_codes), alert.message,
            ])[:16]
            observations.append(IncidentObservation(
                alert=alert,
                position_side="NONE",
                direction="NONE",
                source_position_key=f"AMBIGUOUS:{amb_sig}",
            ))
    return tuple(observations)


def _row_to_record(row: sqlite3.Row) -> GuardianIncidentRecord:
    return GuardianIncidentRecord(
        incident_id=row["incident_id"],
        fingerprint=row["fingerprint"],
        episode_seq=row["episode_seq"],
        account_scope_digest=row["account_scope_digest"],
        symbol=row["symbol"],
        position_side=row["position_side"],
        direction=row["direction"],
        alert_type=row["alert_type"],
        source_position_key=row["source_position_key"],
        is_off_universe=bool(row["is_off_universe"]),
        first_seen_ms=row["first_seen_ms"],
        last_seen_ms=row["last_seen_ms"],
        occurrence_count=row["occurrence_count"],
        current_severity=row["current_severity"],
        max_severity=row["max_severity"],
        state=row["state"],
        last_notified_ms=row["last_notified_ms"],
        next_reminder_ms=row["next_reminder_ms"],
        reminder_count=row["reminder_count"],
        recovered_ms=row["recovered_ms"],
        reopened_ms=row["reopened_ms"],
        evidence_freshness=row["evidence_freshness"],
        last_protection_status=row["last_protection_status"],
        last_distance_to_stop_pct=row["last_distance_to_stop_pct"],
        last_distance_to_liquidation_pct=row["last_distance_to_liquidation_pct"],
        last_alert_id=row["last_alert_id"],
        reopened_from_incident_id=row["reopened_from_incident_id"],
    )


class GuardianIncidentLedger:
    """Versioned SQLite incident lifecycle store with separate idempotent notification outbox."""

    def __init__(self, state_or_path: Path | str, *, policy: GuardianIncidentPolicy | None = None):
        target = Path(state_or_path).absolute()
        self.path = target if target.suffix == ".sqlite" else target / GUARDIAN_INCIDENTS_DB
        self.policy = GuardianIncidentPolicy() if policy is None else policy
        self._is_domain = self.path.name == WORKSPACE_DOMAIN_DB
        secure_database(self.path)
        with self._connect(write=True) as db:
            if self._is_domain:
                ensure_domain_schema(
                    db,
                    primary_app_id=WORKSPACE_DOMAIN_APP_ID,
                    accepted_app_ids=(WORKSPACE_DOMAIN_APP_ID,),
                    primary_user_version=WORKSPACE_DOMAIN_USER_VERSION,
                    accepted_user_versions=(WORKSPACE_DOMAIN_USER_VERSION,),
                    ddl=INCIDENTS_SCHEMA_V1 + INCIDENTS_TRIGGERS_V1,
                    error_cls=BridgeError,
                    error_code="GUARDIAN_LEDGER_WRONG_SCHEMA",
                )
            else:
                ensure_domain_schema(
                    db,
                    primary_app_id=GUARDIAN_INCIDENTS_APP_ID,
                    accepted_app_ids=(GUARDIAN_INCIDENTS_APP_ID, WORKSPACE_DOMAIN_APP_ID),
                    primary_user_version=GUARDIAN_INCIDENTS_USER_VERSION,
                    accepted_user_versions=(GUARDIAN_INCIDENTS_USER_VERSION,),
                    ddl=INCIDENTS_SCHEMA_V1 + INCIDENTS_TRIGGERS_V1,
                    error_cls=BridgeError,
                    error_code="GUARDIAN_LEDGER_WRONG_SCHEMA",
                )

    @contextmanager
    def _connect(self, *, write: bool = False):
        if write:
            with open_rw_sqlite(self.path, row_factory=sqlite3.Row, foreign_keys=True, begin=True) as db:
                yield db
        else:
            with open_readonly_sqlite(
                self.path,
                row_factory=sqlite3.Row,
                foreign_keys=True,
                app_id=(GUARDIAN_INCIDENTS_APP_ID, WORKSPACE_DOMAIN_APP_ID),
                user_version=GUARDIAN_INCIDENTS_USER_VERSION,
                error_cls=BridgeError,
                error_code="GUARDIAN_LEDGER_WRONG_SCHEMA",
            ) as db:
                yield db

    def _is_materially_worse(self, prior: sqlite3.Row, obs: IncidentObservation) -> bool:
        prior_rank = PROTECTION_RISK_RANK.get(prior["last_protection_status"], 0)
        new_rank = PROTECTION_RISK_RANK.get(obs.alert.protection_status, 0)
        if new_rank > prior_rank:
            return True
        delta = self.policy.worsening_delta_pct
        for old_raw, new_raw in (
            (prior["last_distance_to_liquidation_pct"], obs.distance_to_liquidation_pct),
            (prior["last_distance_to_stop_pct"], obs.distance_to_stop_pct),
        ):
            old_val = _parse_dec_or_none(old_raw)
            new_val = _parse_dec_or_none(new_raw)
            if old_val is not None and new_val is not None and (old_val - new_val) >= delta:
                return True
        return False

    def ingest_report(
        self,
        report: GuardianReportV1,
        *,
        account_scope_digest: str,
        now_ms: int | None = None,
        position_identities: dict[tuple[str, str, str], str] | None = None,
    ) -> tuple[IncidentTransition, ...]:
        """Transactionally reconcile a GuardianReportV1 into persistent incident transitions."""
        if type(report) is not GuardianReportV1 or report.bypass_llm is not True:
            raise BridgeError("GUARDIAN_REPORT_REQUIRED")
        scope = sanitized_account_scope_digest(account_scope_digest)
        ts = utc_milliseconds(report.checked_utc) if now_ms is None else now_ms
        if not positive_timestamp(ts):
            raise BridgeError("GUARDIAN_CLOCK_INVALID")

        observations = _extract_observations_from_report(report, position_identities=position_identities)
        venue_or_account_gap = (
            report.account_freshness != "FRESH"
            or any(
                obs.alert.symbol is None and obs.alert.alert_type == "VENUE_HALT_OR_STALE_DATA"
                for obs in observations
            )
        )
        orders_authoritative = (
            not venue_or_account_gap
            and report.normal_orders_status == "OK"
            and report.algo_orders_status == "OK"
        )
        freshness_tag = f"{report.account_freshness}|N:{report.normal_orders_status}|A:{report.algo_orders_status}"

        observed_by_fp: dict[str, IncidentObservation] = {}
        for obs in observations:
            fp = incident_fingerprint(
                account_scope_digest=scope,
                symbol=obs.alert.symbol,
                position_side=obs.position_side,
                direction=obs.direction,
                alert_type=obs.alert.alert_type,
                source_position_key=obs.source_position_key,
            )
            existing = observed_by_fp.get(fp)
            if existing is None or SEVERITY_RANK[obs.alert.severity] > SEVERITY_RANK[existing.alert.severity]:
                observed_by_fp[fp] = obs

        transitions: list[IncidentTransition] = []
        with self._connect(write=True) as db:
            # Bounded retention: prune recovered incidents older than retention window.
            cutoff = ts - self.policy.retention_ms
            db.execute(
                """DELETE FROM guardian_incidents
                   WHERE state='RECOVERED' AND recovered_ms IS NOT NULL AND recovered_ms < ?
                     AND NOT EXISTS (
                         SELECT 1 FROM guardian_incident_notifications n
                         WHERE n.incident_id = guardian_incidents.incident_id
                     )""",
                (cutoff,),
            )

            # 1. Process every currently observed alert.
            for fp, obs in observed_by_fp.items():
                alert = obs.alert
                latest = db.execute(
                    "SELECT * FROM guardian_incidents WHERE fingerprint=? ORDER BY episode_seq DESC LIMIT 1",
                    (fp,),
                ).fetchone()

                if latest is None or latest["state"] == "RECOVERED":
                    episode_seq = 1 if latest is None else latest["episode_seq"] + 1
                    reopened_from = latest["incident_id"] if latest is not None else None
                    new_state = "REOPENED" if latest is not None else "ACTIVE"
                    inc_id = digest(["QUANT_GUARDIAN_INCIDENT_V1", fp, episode_seq])
                    is_critical = alert.severity == "CRITICAL"
                    next_rem = ts + self.policy.reminder_interval_ms if (is_critical and self.policy.max_reminders > 0) else None
                    db.execute(
                        """INSERT INTO guardian_incidents (
                            incident_id, fingerprint, episode_seq, account_scope_digest, symbol,
                            position_side, direction, alert_type, source_position_key, is_off_universe,
                            first_seen_ms, last_seen_ms, occurrence_count, current_severity, max_severity,
                            state, last_notified_ms, next_reminder_ms, reminder_count, recovered_ms,
                            reopened_ms, evidence_freshness, last_protection_status,
                            last_distance_to_stop_pct, last_distance_to_liquidation_pct,
                            last_alert_id, reopened_from_incident_id
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            inc_id, fp, episode_seq, scope, alert.symbol or "PORTFOLIO",
                            obs.position_side, obs.direction, alert.alert_type, obs.source_position_key,
                            int(alert.is_off_universe), ts, ts, 1, alert.severity, alert.severity,
                            new_state, ts if is_critical else None, next_rem, 0, None,
                            ts if new_state == "REOPENED" else None, freshness_tag, alert.protection_status,
                            obs.distance_to_stop_pct, obs.distance_to_liquidation_pct,
                            alert.alert_id, reopened_from,
                        ),
                    )
                    row = db.execute("SELECT * FROM guardian_incidents WHERE incident_id=?", (inc_id,)).fetchone()
                    notify_reason = ("REOPENED" if new_state == "REOPENED" else "INITIAL_CRITICAL") if is_critical else None
                    transitions.append(IncidentTransition(
                        incident=_row_to_record(row),
                        action="REOPENED" if new_state == "REOPENED" else "OPENED",
                        should_notify=is_critical,
                        notify_reason=notify_reason,
                        alert=alert,
                    ))
                    continue

                # Existing open incident (ACTIVE, REOPENED, or OBSERVATION_GAP)
                prev_sev_rank = SEVERITY_RANK[latest["current_severity"]]
                curr_sev_rank = SEVERITY_RANK[alert.severity]
                escalated = curr_sev_rank > prev_sev_rank
                worsened = self._is_materially_worse(latest, obs)
                max_sev = alert.severity if curr_sev_rank > SEVERITY_RANK[latest["max_severity"]] else latest["max_severity"]
                next_state = "REOPENED" if latest["state"] == "REOPENED" else "ACTIVE"
                reminder_due = (
                    alert.severity == "CRITICAL"
                    and latest["next_reminder_ms"] is not None
                    and ts >= latest["next_reminder_ms"]
                    and latest["reminder_count"] < self.policy.max_reminders
                )

                should_notify = False
                notify_reason = None
                action: Literal["UPDATED_DEDUP", "ESCALATED", "WORSENED", "REMINDER_DUE"] = "UPDATED_DEDUP"
                new_last_notified = latest["last_notified_ms"]
                new_rem_count = latest["reminder_count"]
                new_next_rem = latest["next_reminder_ms"]

                if escalated and alert.severity == "CRITICAL":
                    should_notify, notify_reason, action = True, "ESCALATION", "ESCALATED"
                    new_last_notified = ts
                    new_next_rem = ts + self.policy.reminder_interval_ms if new_rem_count < self.policy.max_reminders else None
                elif escalated:
                    action = "ESCALATED"
                elif worsened and alert.severity == "CRITICAL":
                    should_notify, notify_reason, action = True, "MATERIAL_WORSENING", "WORSENED"
                    new_last_notified = ts
                    new_next_rem = ts + self.policy.reminder_interval_ms if new_rem_count < self.policy.max_reminders else None
                elif reminder_due:
                    should_notify, notify_reason, action = True, "REMINDER", "REMINDER_DUE"
                    new_last_notified = ts
                    new_rem_count += 1
                    new_next_rem = (
                        ts + self.policy.reminder_interval_ms
                        if new_rem_count < self.policy.max_reminders else None
                    )
                elif alert.severity == "CRITICAL" and new_next_rem is None and new_rem_count < self.policy.max_reminders:
                    new_next_rem = ts + self.policy.reminder_interval_ms

                db.execute(
                    """UPDATE guardian_incidents SET
                        last_seen_ms=?, occurrence_count=occurrence_count+1,
                        current_severity=?, max_severity=?, state=?,
                        last_notified_ms=?, next_reminder_ms=?, reminder_count=?,
                        evidence_freshness=?, last_protection_status=?,
                        last_distance_to_stop_pct=?, last_distance_to_liquidation_pct=?,
                        last_alert_id=?
                       WHERE incident_id=?""",
                    (
                        max(ts, latest["last_seen_ms"]), alert.severity, max_sev, next_state,
                        new_last_notified, new_next_rem, new_rem_count,
                        freshness_tag, alert.protection_status,
                        obs.distance_to_stop_pct, obs.distance_to_liquidation_pct,
                        alert.alert_id, latest["incident_id"],
                    ),
                )
                row = db.execute("SELECT * FROM guardian_incidents WHERE incident_id=?", (latest["incident_id"],)).fetchone()
                transitions.append(IncidentTransition(
                    incident=_row_to_record(row),
                    action=action,
                    should_notify=should_notify,
                    notify_reason=notify_reason,
                    alert=alert,
                ))

            # 2. Reconcile open incidents NOT present in current report:
            #    Never recover on stale/missing/partial/unknown snapshot!
            open_rows = db.execute(
                "SELECT * FROM guardian_incidents WHERE account_scope_digest=? AND state IN ('ACTIVE','OBSERVATION_GAP','REOPENED')",
                (scope,),
            ).fetchall()
            for row in open_rows:
                if row["fingerprint"] in observed_by_fp:
                    continue
                needs_orders = row["alert_type"] in STOP_ORDER_DEPENDENT_ALERTS
                can_confirm_recovery = (
                    (orders_authoritative if needs_orders else not venue_or_account_gap)
                    and report.account_freshness == "FRESH"
                )
                # Portfolio VENUE_HALT_OR_STALE_DATA recovers as soon as account is FRESH & not halted
                if row["symbol"] == "PORTFOLIO" and row["alert_type"] == "VENUE_HALT_OR_STALE_DATA":
                    can_confirm_recovery = not venue_or_account_gap and report.account_freshness == "FRESH"

                if not can_confirm_recovery:
                    if row["state"] != "OBSERVATION_GAP":
                        db.execute(
                            "UPDATE guardian_incidents SET state='OBSERVATION_GAP', evidence_freshness=? WHERE incident_id=?",
                            (freshness_tag, row["incident_id"]),
                        )
                        updated = db.execute(
                            "SELECT * FROM guardian_incidents WHERE incident_id=?", (row["incident_id"],),
                        ).fetchone()
                        transitions.append(IncidentTransition(
                            incident=_row_to_record(updated),
                            action="OBSERVATION_GAP",
                            should_notify=False,
                            notify_reason=None,
                        ))
                    continue

                # Fresh authoritative observation explicitly confirms condition absent -> RECOVERED!
                was_critical = row["max_severity"] == "CRITICAL"
                db.execute(
                    """UPDATE guardian_incidents
                       SET state='RECOVERED', recovered_ms=?, next_reminder_ms=NULL, evidence_freshness=?
                       WHERE incident_id=?""",
                    (ts, freshness_tag, row["incident_id"]),
                )
                updated = db.execute(
                    "SELECT * FROM guardian_incidents WHERE incident_id=?", (row["incident_id"],),
                ).fetchone()
                transitions.append(IncidentTransition(
                    incident=_row_to_record(updated),
                    action="RECOVERED",
                    should_notify=was_critical,
                    notify_reason="RECOVERY" if was_critical else None,
                ))

        return tuple(transitions)

    def notification_key(self, incident_id: str, trigger_reason: str, occurrence_or_seq: int) -> str:
        return digest(["QUANT_GUARDIAN_NOTIFY_V1", incident_id, trigger_reason, occurrence_or_seq])

    def notification_state(self, notification_key: str) -> str:
        with self._connect() as db:
            if not sqlite_table_exists(db, "guardian_incident_notifications"):
                return "NOT_SENT"
            row = db.execute(
                "SELECT state FROM guardian_incident_notifications WHERE notification_key=? ORDER BY seq DESC LIMIT 1",
                (notification_key,),
            ).fetchone()
            if row is None:
                return "NOT_SENT"
            return {
                "PROVIDER_ACK": "SENT",
                "FAILED": "FAILED",
                "ATTEMPTED": "UNKNOWN_DELIVERY",
                "UNKNOWN_DELIVERY": "UNKNOWN_DELIVERY",
            }[row["state"]]

    def dispatch_notification(
        self,
        transition: IncidentTransition,
        *,
        sender,
        now_ms: int,
    ) -> dict:
        """Idempotently dispatch one deterministic NO-LLM notification with outbox protection.

        An uncertain ACK records UNKNOWN_DELIVERY and blocks duplicate sends until reconciled.
        """
        if not transition.should_notify or transition.notify_reason is None:
            return {
                "incident_id": transition.incident.incident_id,
                "status": "SUPPRESSED_ACTIVE_DEDUP",
                "delivery_status": "NOT_NEEDED",
                "delivery_label": DELIVERY_LABEL_NO_LLM,
                "bypass_llm": True,
            }
        seq_token = (
            transition.incident.reminder_count
            if transition.notify_reason == "REMINDER"
            else transition.incident.occurrence_count
        )
        nkey = self.notification_key(transition.incident.incident_id, transition.notify_reason, seq_token)
        with self._connect(write=True) as db:
            prior = db.execute(
                "SELECT state, message_id FROM guardian_incident_notifications WHERE notification_key=? ORDER BY seq DESC LIMIT 1",
                (nkey,),
            ).fetchone()
            if prior is not None:
                if prior["state"] == "PROVIDER_ACK":
                    return {
                        "incident_id": transition.incident.incident_id,
                        "notification_key": nkey,
                        "status": "ALREADY_SENT",
                        "delivery_status": "SENT",
                        "message_id": prior["message_id"],
                        "delivery_label": DELIVERY_LABEL_NO_LLM,
                        "bypass_llm": True,
                    }
                if prior["state"] in ("ATTEMPTED", "UNKNOWN_DELIVERY"):
                    return {
                        "incident_id": transition.incident.incident_id,
                        "notification_key": nkey,
                        "status": "UNKNOWN_DELIVERY",
                        "delivery_status": "UNKNOWN_DELIVERY",
                        "delivery_label": DELIVERY_LABEL_NO_LLM,
                        "bypass_llm": True,
                    }
                return {
                    "incident_id": transition.incident.incident_id,
                    "notification_key": nkey,
                    "status": "FAILED",
                    "delivery_status": "FAILED",
                    "delivery_label": DELIVERY_LABEL_NO_LLM,
                    "bypass_llm": True,
                }
            db.execute(
                """INSERT INTO guardian_incident_notifications (
                    notification_key, incident_id, trigger_reason, delivery_label,
                    bypass_llm, state, time_ms, message_id
                ) VALUES (?,?,?,?,1,'ATTEMPTED',?,NULL)""",
                (nkey, transition.incident.incident_id, transition.notify_reason, DELIVERY_LABEL_NO_LLM, now_ms),
            )

        # Invoke deterministic sender outside DB transaction.
        try:
            outcome = sender(transition, nkey)
        except Exception as exc:
            LOG.exception("GUARDIAN_DELIVERY_FAILURE type=%s", type(exc).__name__, exc_info=False)
            outcome = {"status": "UNKNOWN_DELIVERY"}

        outcome = outcome if type(outcome) is dict else {}
        status = outcome.get("status")
        msg_id = outcome.get("message_id")
        if status in ("SENT", "ALREADY_SENT") and isinstance(msg_id, str) and _MESSAGE_ID.fullmatch(msg_id):
            final_state, final_msg = "PROVIDER_ACK", msg_id
        elif status == "FAILED":
            final_state, final_msg = "FAILED", None
        else:
            final_state, final_msg = "UNKNOWN_DELIVERY", None

        with self._connect(write=True) as db:
            db.execute(
                """INSERT INTO guardian_incident_notifications (
                    notification_key, incident_id, trigger_reason, delivery_label,
                    bypass_llm, state, time_ms, message_id
                ) VALUES (?,?,?,?,1,?,?,?)""",
                (nkey, transition.incident.incident_id, transition.notify_reason,
                 DELIVERY_LABEL_NO_LLM, final_state, now_ms, final_msg),
            )
        return {
            "incident_id": transition.incident.incident_id,
            "notification_key": nkey,
            "trigger_reason": transition.notify_reason,
            "status": "SENT" if final_state == "PROVIDER_ACK" else final_state,
            "delivery_status": "SENT" if final_state == "PROVIDER_ACK" else final_state,
            "delivery_label": DELIVERY_LABEL_NO_LLM,
            "bypass_llm": True,
            **({"message_id": final_msg} if final_msg else {}),
        }

    def reconcile_notification(self, notification_key: str, *, message_id: str, now_ms: int) -> dict:
        """Record an independently verified provider ACK for an UNKNOWN_DELIVERY notification."""
        if not sha256_text(notification_key) or type(message_id) is not str or _MESSAGE_ID.fullmatch(message_id) is None:
            raise BridgeError("OUTBOX_ACK_INVALID")
        with self._connect(write=True) as db:
            prior = db.execute(
                "SELECT * FROM guardian_incident_notifications WHERE notification_key=? ORDER BY seq DESC LIMIT 1",
                (notification_key,),
            ).fetchone()
            if prior is None:
                raise BridgeError("OUTBOX_DELIVERY_NOT_AMBIGUOUS")
            if prior["state"] == "PROVIDER_ACK" and prior["message_id"] == message_id:
                return {"notification_key": notification_key, "status": "ALREADY_SENT", "message_id": message_id}
            if prior["state"] not in ("ATTEMPTED", "UNKNOWN_DELIVERY"):
                raise BridgeError("OUTBOX_DELIVERY_NOT_AMBIGUOUS")
            db.execute(
                """INSERT INTO guardian_incident_notifications (
                    notification_key, incident_id, trigger_reason, delivery_label,
                    bypass_llm, state, time_ms, message_id
                ) VALUES (?,?,?,?,1,'PROVIDER_ACK',?,?)""",
                (notification_key, prior["incident_id"], prior["trigger_reason"],
                 DELIVERY_LABEL_NO_LLM, now_ms, message_id),
            )
        return {"notification_key": notification_key, "status": "SENT", "message_id": message_id}

    def list_incidents(
        self,
        *,
        account_scope_digest: str | None = None,
        states: tuple[str, ...] | None = None,
        limit: int = 50,
    ) -> tuple[GuardianIncidentRecord, ...]:
        clauses = []
        params: list[object] = []
        if account_scope_digest is not None:
            clauses.append("account_scope_digest=?")
            params.append(sanitized_account_scope_digest(account_scope_digest))
        if states is not None:
            if any(s not in INCIDENT_STATES for s in states):
                raise BridgeError("GUARDIAN_QUERY_INVALID")
            placeholders = ",".join("?" for _ in states)
            clauses.append(f"state IN ({placeholders})")
            params.extend(states)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._connect() as db:
            if not sqlite_table_exists(db, "guardian_incidents"):
                return ()
            rows = db.execute(
                f"SELECT * FROM guardian_incidents {where} ORDER BY last_seen_ms DESC, incident_id LIMIT ?",
                tuple(params),
            ).fetchall()
        return tuple(_row_to_record(row) for row in rows)

    def get_incident(self, incident_id: str) -> GuardianIncidentRecord | None:
        with self._connect() as db:
            if not sqlite_table_exists(db, "guardian_incidents"):
                return None
            row = db.execute("SELECT * FROM guardian_incidents WHERE incident_id=?", (incident_id,)).fetchone()
            return _row_to_record(row) if row is not None else None

    def incident_notifications(self, incident_id: str, *, limit: int = 10) -> tuple[dict, ...]:
        with self._connect() as db:
            if not sqlite_table_exists(db, "guardian_incident_notifications"):
                return ()
            rows = db.execute(
                """SELECT notification_key, trigger_reason, delivery_label, bypass_llm, state, time_ms, message_id
                   FROM guardian_incident_notifications WHERE incident_id=? ORDER BY seq DESC LIMIT ?""",
                (incident_id, limit),
            ).fetchall()
        return tuple(dict(row) for row in rows)

    def snapshot_summary(self, *, account_scope_digest: str | None = None) -> dict:
        incidents = self.list_incidents(account_scope_digest=account_scope_digest, limit=50)
        return {
            "total": len(incidents),
            "active_count": sum(1 for row in incidents if row.state in ("ACTIVE", "REOPENED")),
            "observation_gap_count": sum(1 for row in incidents if row.state == "OBSERVATION_GAP"),
            "recovered_count": sum(1 for row in incidents if row.state == "RECOVERED"),
            "critical_open_count": sum(
                1 for row in incidents if row.state in OPEN_INCIDENT_STATES and row.current_severity == "CRITICAL"
            ),
            "incidents": [asdict(row) for row in incidents],
        }


_INCIDENT_REASON_COPY = {
    "INITIAL_CRITICAL": ("red", "stop", "首次紧急触发", "守卫首次检测到紧急风险条件。"),
    "ESCALATION": ("red", "stop", "升级为紧急", "既有守卫事件已升级至 CRITICAL 级别。"),
    "MATERIAL_WORSENING": ("red", "stop", "风险实质恶化", "保护状态恶化或距止损/强平距离显著收窄。"),
    "REMINDER": ("red", "stop", "持续未恢复提醒", "紧急守卫事件仍未恢复，按有限周期提醒。"),
    "RECOVERY": ("green", "gain", "已确认恢复", "经实时权威账户与订单快照确认，原紧急风险条件已解除。"),
    "REOPENED": ("red", "stop", "恢复后重开", "此前已恢复的守卫条件再次出现，已建立关联新轮次事件。"),
}


def render_guardian_incident_card(
    transition: IncidentTransition,
    *,
    include_private_levels: bool = False,
    native: bool = False,
) -> dict:
    """Render a deterministic NO-LLM Guardian incident transition card (including RECOVERY).

    Supports OPENED/INITIAL_CRITICAL, ESCALATED, MATERIAL_WORSENING, REMINDER,
    RECOVERED (without requiring GuardianAlertV1), and REOPENED transitions.
    """
    from quant_core.position_guardian import GUARDIAN_DISCLAIMER

    from .review_privacy import redact_untrusted_text
    from .v6_ui import (
        _GUARDIAN_COPY,
        _GUARDIAN_PROTECTION,
        _escape_v4_text,
        block,
        display,
        utc8,
        utc8_short,
    )

    if type(transition) is not IncidentTransition:
        raise ValueError("GUARDIAN_INCIDENT_TRANSITION_REQUIRED")
    if transition.should_notify is not True or transition.notify_reason not in INCIDENT_NOTIFY_REASONS:
        raise ValueError("GUARDIAN_INCIDENT_TRANSITION_NOT_NOTIFIABLE")
    if type(native) is not bool or type(include_private_levels) is not bool:
        raise ValueError("GUARDIAN_RENDERER_FLAG_INVALID")

    inc = transition.incident
    reason = transition.notify_reason
    alert = transition.alert
    if reason == "RECOVERY":
        if inc.state != "RECOVERED" or inc.max_severity != "CRITICAL" or not positive_timestamp(inc.recovered_ms):
            raise ValueError("GUARDIAN_RECOVERY_TRANSITION_INVALID")
        event_ms = inc.recovered_ms
        event_utc = utc8(event_ms)
    else:
        if type(alert) is not GuardianAlertV1 or alert.severity != "CRITICAL":
            raise ValueError("CRITICAL_GUARDIAN_ALERT_REQUIRED")
        if alert.delivery_label != DELIVERY_LABEL_NO_LLM or alert.bypass_llm is not True:
            raise ValueError("GUARDIAN_ALERT_MUST_BYPASS_LLM")
        event_ms = inc.last_seen_ms
        event_utc = alert.generated_utc

    template, tone, reason_zh, summary_zh = _INCIDENT_REASON_COPY[reason]
    sym_label = inc.symbol or "PORTFOLIO"
    leg_label = f"{inc.position_side}/{inc.direction}"
    scope_tag = "OFF_UNIVERSE_POSITION" if inc.is_off_universe else "PORTFOLIO_SCOPE"
    inc_fp = inc.incident_id[:12]

    if native:
        from . import v6_ui as v6
        from .v6_ui import (
            caption,
            colored,
        )

        scope_zh = f"{sym_label} ({leg_label})" + ("（监控币种外）" if inc.is_off_universe else "")
        when_txt = utc8_short(event_ms)
        if reason == "RECOVERY":
            next_action = "当前紧急告警已解除；如需核验可打开只读风控中心查看完整快照。"
            status_line = (
                f"事件轮次 #{inc.episode_seq} · 累计确认 {inc.occurrence_count} 次 · "
                f"恢复依据 {_escape_v4_text(inc.evidence_freshness)}"
            )
        else:
            kind = "MISSING_PROTECTIVE_STOP" if inc.alert_type == "UNPROTECTED_POSITION" else inc.alert_type
            _, cause_zh, next_action = _GUARDIAN_COPY.get(
                kind, ("状态待核", summary_zh, "请在交易所核对当前持仓与保护性订单。"),
            )
            summary_zh = f"{summary_zh} {cause_zh}"
            prot_zh = _GUARDIAN_PROTECTION.get(inc.last_protection_status, inc.last_protection_status)
            status_line = (
                f"事件轮次 #{inc.episode_seq} · 累计确认 {inc.occurrence_count} 次 · "
                f"提醒 {inc.reminder_count} 次 · 保护状态 {prot_zh}"
            )

        body = [
            v6.caption(f"{_escape_v4_text(scope_zh)} · {when_txt}", icon="guard"),
            v6.callout(f"{reason_zh} · {summary_zh}", tone, icon="guard"),
            v6.metrics(
                v6.metric("事件轮次", f"#{inc.episode_seq}", "primary", icon="audit"),
                v6.metric("累计确认", str(inc.occurrence_count), "primary", icon="activity"),
                v6.metric("提醒次数", str(inc.reminder_count), "warn" if inc.reminder_count else "primary", icon="watch"),
            ),
            v6.callout(status_line, "primary", icon="activity"),
            v6.callout(next_action, "primary", icon="inspect"),
            v6.caption(colored("规则告警 · 只读 · 下单关闭 (TRADE DISABLED) · 无 AI", "secondary")),
        ]
        audit_rows = [
            f"事件 ID `{inc_fp}` · 动作 `{transition.action}` · 触发 `{reason}`",
            f"告警类型 `{inc.alert_type}` · 最高级别 `{inc.max_severity}` · 状态 `{inc.state}`",
            f"保护状态 `{inc.last_protection_status}` · 证据 `{_escape_v4_text(inc.evidence_freshness)}`",
            f"投递标识 `{DELIVERY_LABEL_NO_LLM}` · `{GUARDIAN_DISCLAIMER}`",
        ]
        if inc.reopened_from_incident_id:
            audit_rows.append(f"关联前序事件 `{inc.reopened_from_incident_id[:12]}`")
        if alert is not None:
            safe_codes = "、".join(_escape_v4_text(code) for code in alert.reason_codes)
            audit_rows.append(f"原因代码 {safe_codes or '缺失'}")
            if include_private_levels:
                for label, value in (
                    ("标记价", alert.mark_price),
                    ("强平价", alert.liquidation_price),
                    ("手动计划止损", alert.manual_plan_stop),
                ):
                    if value is not None:
                        audit_rows.append(f"{label} {display(value)}")
        body.append(v6.panel("事件审计（无 LLM 旁路）", "incident_audit",
                             caption("  \n".join(audit_rows)), icon="audit"))
        return v6.card(v6.header(f"持仓守卫 · {reason_zh}", template=template, icon="guard",
                                status=(tone, reason_zh)), body)

    lines = [
        f"Position Guardian Incident · {DELIVERY_LABEL_NO_LLM}",
        f"Transition: {transition.action} ({reason}) · Incident: {inc_fp} · Episode: #{inc.episode_seq}",
        f"Alert: {inc.alert_type} · Leg: {leg_label} · Severity: {inc.current_severity}/{inc.max_severity} · Scope: {scope_tag}",
        f"State: {inc.state} · Occurrences: {inc.occurrence_count} · Reminders: {inc.reminder_count}",
        f"Protection status: {inc.last_protection_status} · Freshness: {redact_untrusted_text(inc.evidence_freshness)}",
    ]
    if reason == "RECOVERY":
        lines.append(f"Recovered at: {event_utc} (authoritative fresh snapshot verified)")
    else:
        assert alert is not None
        if include_private_levels:
            lines.append(f"Mark price: {display(alert.mark_price)} · Liquidation price: {display(alert.liquidation_price)}")
        lines.append(f"Reasons: {', '.join(redact_untrusted_text(code) for code in alert.reason_codes)}")
    if inc.reopened_from_incident_id:
        lines.append(f"Reopened from incident: {inc.reopened_from_incident_id[:12]}")
    elements = [
        *block(*lines),
        {"tag": "note", "elements": [{"tag": "plain_text", "content": (
            f"{DELIVERY_LABEL_NO_LLM} · TRADE DISABLED · {GUARDIAN_DISCLAIMER} · {event_utc}"
        )}]},
    ]
    return {
        "header": {
            "template": template,
            "title": {
                "tag": "plain_text",
                "content": f"{sym_label} · {reason} · {inc.alert_type} · {DELIVERY_LABEL_NO_LLM}",
            },
        },
        "elements": elements,
    }
