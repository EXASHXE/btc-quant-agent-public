"""Read-only probes and sanitized operational projections."""

from decimal import Decimal

from quant_core.pilot1 import STEP
from quant_core.shadow_v2 import SHADOW_OBSERVATIONS_TABLE
from quant_core.strategy_b2_adapter import B2_STRATEGY_SPEC
from quant_transport.sqlite_util import open_readonly_sqlite, sqlite_table_exists

from ..agent.memory import StructuredMemory
from ..config import DOMAINS
from ..execution_store import ExecutionReader
from ..pilot1 import paper_opportunities, registered_manifests
from ..schemas import amount, envelope
from ..terminal_store import (
    APP_ID as TERMINAL_APP_ID,
)
from ..terminal_store import (
    BURNIN_NOTIFICATION_OUTBOX_TABLE,
    BURNIN_TELEMETRY_TABLE,
)
from . import READ_ERRORS, source
from .opportunities import _read_shadow_v2_opportunities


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
    exec_probe = ExecutionReader(config.execution_db).probe()
    result["trade_execution"] = exec_probe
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


def execution_worker_heartbeat(config, now_ms, ttl_ms=120_000):
    reader = ExecutionReader(config.execution_db)
    ws = reader.read_worker_state()
    if ws is None:
        return envelope(
            ["trade_execution"],
            tick_state=None,
            account_state=None,
            trade_mode=config.trade_mode,
        )
    if reader.pilot_checkpoint() is not None:
        ttl_ms = max(ttl_ms, 2 * STEP)
    return envelope(
        ["trade_execution"],
        ws["heartbeat_ms"],
        now_ms=now_ms,
        ttl_ms=ttl_ms,
        tick_state=ws["account_state"],
        account_state=ws["account_state"],
        trade_mode=ws["trade_mode"],
        kill_switch_armed=ws["kill_switch_armed"],
        daily_loss_tier=ws["daily_loss_tier"],
    )


def transport_rate(config, now_ms):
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


def active_strategy_manifests(config, now_ms) -> list[dict]:
    manifests: list[dict] = [
        {
            "strategy_id": B2_STRATEGY_SPEC.strategy_id,
            "strategy_version": B2_STRATEGY_SPEC.version,
            "spec_sha256": B2_STRATEGY_SPEC.spec_sha256,
            "observation_mode": "ELIGIBLE",
        }
    ]
    registered = registered_manifests(config, now_ms)

    def identity(row):
        return row["strategy_id"], row["spec_sha256"], row["observation_mode"]

    index = {identity(row): row for row in registered}
    try:
        with source(config, "prospective_scorecard") as db:
            if sqlite_table_exists(db, SHADOW_OBSERVATIONS_TABLE):
                rows = db.execute(
                    f"""SELECT DISTINCT strategy_id, strategy_version, spec_sha256,
                        artifact_sha256, observation_mode FROM {SHADOW_OBSERVATIONS_TABLE}
                        WHERE cycle_ms<=? ORDER BY strategy_id, strategy_version, spec_sha256""",
                    (now_ms,),
                )
                for row in rows:
                    index.setdefault(identity(row), dict(row))
        latest = _read_shadow_v2_opportunities(config, now_ms)
    except READ_ERRORS:
        latest = []
    try:
        latest.extend(paper_opportunities(config, now_ms))
    except READ_ERRORS:
        pass
    seen = set()
    for item in sorted(latest, key=lambda r: (-r["as_of_ms"], r["symbol"])):
        key = identity(item)
        if key in index and key not in seen:
            seen.add(key)
            index[key].update(
                {
                    field: item[field]
                    for field in (
                        "filter_meta",
                        "batch_sync_count",
                        "symbol",
                        "as_of_ms",
                        "exit_policy",
                    )
                }
            )
    manifests.extend(index.values())
    return manifests


def pilot_burnin_status(config, *, store=None) -> dict | None:
    """Read persisted PILOT-1 burn-in telemetry strictly read-only from terminal_app.sqlite."""
    row = None
    pending_notifications = 0
    try:
        if store is not None:
            row = store.read_burnin_telemetry()
            pending_notifications = store.count_pending_notification_outbox()
        elif config.terminal_db.exists():
            with open_readonly_sqlite(
                config.terminal_db,
                app_id=TERMINAL_APP_ID,
                user_version=1,
                require_delete_journal=True,
            ) as db:
                if sqlite_table_exists(db, BURNIN_TELEMETRY_TABLE):
                    raw = db.execute(
                        f"""SELECT runner_id, updated_ms, last_slot_ms, latest_venue_slot_ms,
                                   cursor_lag_slots, venue_clock_offset_ms, venue_bracket_width_ms,
                                   consecutive_errors, degraded_reason, last_slot_mode,
                                   live_slot_count, backfill_slot_count,
                                   last_live_slot_ms, last_backfill_slot_ms,
                                   last_live_completed_ms, last_live_latency_ms,
                                   catchup_mode, max_catchup_slots
                            FROM {BURNIN_TELEMETRY_TABLE}
                            WHERE runner_id='pilot1_stage_a'"""
                    ).fetchone()
                    if raw is not None:
                        row = {
                            "runner_id": raw[0],
                            "updated_ms": int(raw[1]),
                            "last_slot_ms": raw[2],
                            "latest_venue_slot_ms": raw[3],
                            "cursor_lag_slots": raw[4],
                            "venue_clock_offset_ms": raw[5],
                            "venue_bracket_width_ms": raw[6],
                            "consecutive_errors": int(raw[7]),
                            "degraded_reason": raw[8],
                            "last_slot_mode": raw[9],
                            "live_slot_count": int(raw[10]),
                            "backfill_slot_count": int(raw[11]),
                            "last_live_slot_ms": raw[12],
                            "last_backfill_slot_ms": raw[13],
                            "last_live_completed_ms": raw[14],
                            "last_live_latency_ms": raw[15],
                            "catchup_mode": raw[16],
                            "max_catchup_slots": raw[17],
                        }
                if sqlite_table_exists(db, BURNIN_NOTIFICATION_OUTBOX_TABLE):
                    cnt = db.execute(
                        f"SELECT count(*) FROM {BURNIN_NOTIFICATION_OUTBOX_TABLE} WHERE status='PENDING'"
                    ).fetchone()
                    pending_notifications = int(cnt[0]) if cnt is not None else 0
    except READ_ERRORS:
        return None
    if row is None:
        return None
    degraded = row["consecutive_errors"] > 0 or row["degraded_reason"] is not None
    return {
        "status": "DEGRADED" if degraded else "HEALTHY",
        "updated_ms": row["updated_ms"],
        "last_slot_ms": row["last_slot_ms"],
        "latest_venue_slot_ms": row["latest_venue_slot_ms"],
        "cursor_lag_slots": row["cursor_lag_slots"],
        "venue_clock_offset_ms": row["venue_clock_offset_ms"],
        "venue_bracket_width_ms": row["venue_bracket_width_ms"],
        "consecutive_errors": row["consecutive_errors"],
        "degraded_reason": row["degraded_reason"],
        "last_slot_mode": row["last_slot_mode"],
        "live_slot_count": row["live_slot_count"],
        "backfill_slot_count": row["backfill_slot_count"],
        "last_live_slot_ms": row["last_live_slot_ms"],
        "last_backfill_slot_ms": row["last_backfill_slot_ms"],
        "last_live_completed_ms": row["last_live_completed_ms"],
        "last_live_latency_ms": row["last_live_latency_ms"],
        "catchup_mode": row["catchup_mode"],
        "max_catchup_slots": row["max_catchup_slots"],
        "pending_notifications": pending_notifications,
    }


def ops(config, now_ms, *, store=None):
    radar = heartbeat(config, "radar_ops", now_ms, config.market_ttl_ms)
    guardian = heartbeat(config, "guardian_ticks", now_ms, 120_000)
    exec_worker = execution_worker_heartbeat(config, now_ms, 120_000)
    try:
        with source(config, "radar_ops") as db:
            count = db.execute(
                "SELECT sum(llm_calls_used) FROM runtime_cycles WHERE cycle_utc>=strftime('%Y-%m-%dT%H:%M:%fZ',?/1000.0,'unixepoch','-1 hour') AND cycle_utc<=strftime('%Y-%m-%dT%H:%M:%fZ',?/1000.0,'unixepoch')",
                (now_ms, now_ms),
            ).fetchone()[0]
    except READ_ERRORS:
        count = None

    ai_info = {"calls_last_hour": count, "tokens": None, "token_usage_source": "unknown", "cost": None}
    if store is not None:
        try:
            usage = StructuredMemory(store).ai_usage_last_hour(now_ms)
            ai_info["runs_last_hour"] = usage["runs_last_hour"]
            ai_info["fallback_runs_last_hour"] = usage["fallback_runs_last_hour"]
            ai_info["tokens"] = usage["tokens"]
            ai_info["token_usage_source"] = usage["token_usage_source"]
            ai_info["cost"] = usage["cost"]
            if ai_info["calls_last_hour"] is None and usage["runs_last_hour"]:
                ai_info["calls_last_hour"] = usage["runs_last_hour"]
        except READ_ERRORS:
            pass

    stamps = [h["as_of_ms"] for h in (radar, guardian) if h["as_of_ms"] is not None]
    state = (
        "UNAVAILABLE"
        if not stamps
        else "AVAILABLE"
        if all(h["freshness_status"] == "AVAILABLE" for h in (radar, guardian))
        else "STALE"
    )
    return envelope(
        ["radar_ops", "guardian_ticks", "market_evidence", "trade_execution"],
        min(stamps, default=None),
        status=state,
        radar=radar,
        guardian=guardian,
        execution_worker=exec_worker,
        transport=transport_rate(config, now_ms),
        databases=probes(config),
        strategy_manifests=active_strategy_manifests(config, now_ms),
        ai=ai_info,
        pilot_burnin=pilot_burnin_status(config, store=store),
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
