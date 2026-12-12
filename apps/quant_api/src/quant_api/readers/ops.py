"""Read-only probes and sanitized operational projections."""

from decimal import Decimal

from ..config import DOMAINS
from ..schemas import amount, envelope
from . import READ_ERRORS, source


def probes(config):
    result = {}
    for name in DOMAINS:
        try:
            with source(config, name) as db:
                db.execute("SELECT name FROM sqlite_schema LIMIT 1").fetchone()
            result[name] = {
                "read_only": True,
                "status": "AVAILABLE",
                "size_bytes": config.domain(name).stat().st_size,
            }
        except READ_ERRORS:
            result[name] = {"read_only": True, "status": "UNAVAILABLE", "size_bytes": None}
    return result


def heartbeat(config, store, now_ms, ttl_ms):
    try:
        with source(config, store) as db:
            row = db.execute(
                "SELECT tick,state,cycles FROM ticks WHERE tick<=? ORDER BY tick DESC LIMIT 1",
                (now_ms,),
            ).fetchone()
        if row:
            return envelope(
                [store],
                row["tick"],
                now_ms=now_ms,
                ttl_ms=ttl_ms,
                tick_state=row["state"],
                cycles=row["cycles"],
            )
    except READ_ERRORS:
        pass
    return envelope([store], tick_state=None, cycles=None)


def transport_rate(config, now_ms):
    # Denominator: completed/failed runs in a rolling hour (not per HTTP request).
    try:
        with source(config, "market_evidence") as db:
            total, failed = db.execute(
                """SELECT count(*),sum(CASE WHEN issue='TLS_OR_WIRE_FAILURE' THEN 1 ELSE 0 END)
                FROM runs WHERE started_ms>? AND started_ms<=? AND state IN ('COMPLETE','FAILED')""",
                (now_ms - 3_600_000, now_ms),
            ).fetchone()
        return {
            "window_ms": 3_600_000,
            "denominator": "TERMINAL_RUNS",
            "runs": total,
            "failures": failed or 0,
            "rate": amount(Decimal(failed or 0) / total) if total else None,
        }
    except READ_ERRORS:
        return {
            "window_ms": 3_600_000,
            "denominator": "TERMINAL_RUNS",
            "runs": None,
            "failures": None,
            "rate": None,
        }


def ops(config, now_ms):
    radar = heartbeat(config, "radar_ops", now_ms, config.market_ttl_ms)
    guardian = heartbeat(config, "guardian_ticks", now_ms, 120_000)
    try:
        with source(config, "radar_ops") as db:
            count = db.execute(
                "SELECT sum(llm_calls_used) FROM runtime_cycles WHERE cycle_utc>=strftime('%Y-%m-%dT%H:%M:%fZ',?/1000.0,'unixepoch','-1 hour') AND cycle_utc<=strftime('%Y-%m-%dT%H:%M:%fZ',?/1000.0,'unixepoch')",
                (now_ms, now_ms),
            ).fetchone()[0]
    except READ_ERRORS:
        count = None
    stamps = [h["as_of_ms"] for h in (radar, guardian) if h["as_of_ms"] is not None]
    state = (
        "UNAVAILABLE"
        if not stamps
        else "AVAILABLE"
        if all(h["freshness_status"] == "AVAILABLE" for h in (radar, guardian))
        else "STALE"
    )
    return envelope(
        ["radar_ops", "guardian_ticks", "market_evidence"],
        min(stamps, default=None),
        status=state,
        radar=radar,
        guardian=guardian,
        transport=transport_rate(config, now_ms),
        databases=probes(config),
        ai={"calls_last_hour": count, "tokens": None, "cost": None},
    )


def incidents(config, now_ms):
    try:
        with source(config, "workspace_state") as db:
            rows = db.execute(
                """SELECT incident_id,alert_type,state,current_severity,first_seen_ms,last_seen_ms,
                occurrence_count,evidence_freshness,
                EXISTS(SELECT 1 FROM guardian_incident_notifications n
                       WHERE n.incident_id=i.incident_id AND n.state='PROVIDER_ACK') provider_ack
                FROM guardian_incidents i WHERE last_seen_ms<=? ORDER BY last_seen_ms DESC LIMIT 100""",
                (now_ms,),
            ).fetchall()
        items = [
            dict(row)
            | {"provider_ack": bool(row["provider_ack"]), "acknowledgment_status": "UNKNOWN"}
            for row in rows
        ]
        stamp = max((i["last_seen_ms"] for i in items), default=None)
        return envelope(
            ["workspace_state"], stamp, now_ms=now_ms, ttl_ms=config.market_ttl_ms, incidents=items
        )
    except READ_ERRORS:
        return envelope(["workspace_state"], incidents=[])
