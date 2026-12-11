"""UTC grid, durable reservation and exact cost of the frozen Plan A collector."""

from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from quant_core.plan_manifest import CANARY, NominalPlanManifestV1, plan_a
from quant_transport.budget import secure_database
from quant_transport.routes import DAILY_REQUEST_LIMIT, DAILY_WEIGHT_LIMIT, FAMILIES, SYMBOLS
from quant_transport.sqlite_util import (
    RADAR_OPS_DOMAIN_APP_ID,
    RADAR_OPS_DOMAIN_DB,
    RADAR_OPS_DOMAIN_USER_VERSION,
    ensure_domain_schema,
    open_rw_sqlite,
)

__all__ = ['CANARY', 'plan_a']

CADENCE = "15m-5m"
POLICY = "S5_UTC15_NORMAL_UTC5_ACTIVE_UTC4H_SUMMARY_FULL_PLAN_V1"
CALENDAR = "*-*-* *:00/5:15 UTC"
TICK_MS = 300_000
CLOSE_OFFSET_MS = 15_000
LATE_MS = 45_000
NORMAL_MS = 900_000
SUMMARY_MS = 14_400_000
DAILY_MAX = (288, DAILY_REQUEST_LIMIT, DAILY_WEIGHT_LIMIT)
APP_ID = 0x51533554
GUARDIAN_INTERVAL_MS = 60_000
GUARDIAN_LATE_MS = 30_000
GUARDIAN_CALENDAR = "*-*-* *:*:00 UTC"


def guardian_tick(wall_ms: int) -> int | None:
    tick = wall_ms // GUARDIAN_INTERVAL_MS * GUARDIAN_INTERVAL_MS
    return tick if tick > 0 and wall_ms - tick < GUARDIAN_LATE_MS else None


def current_tick(now: datetime, *, normal_minutes=15, active_minutes=5) -> tuple[int, str, bool] | None:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("UTC_CLOCK_REQUIRED")
    wall_ms = int(now.timestamp() * 1000)
    grid = active_minutes * 60_000
    tick = wall_ms // grid * grid
    if wall_ms <= 0 or not CLOSE_OFFSET_MS <= wall_ms - tick <= LATE_MS:
        return None
    return tick, "NORMAL" if tick % (normal_minutes * 60_000) == 0 else "ACTIVE", tick % SUMMARY_MS == 0


def plan_cost(cutoff_ms: int, assumed_funding: int, symbols=SYMBOLS) -> dict:
    plan = NominalPlanManifestV1.for_plan("S3_PLAN_A", cutoff_ms, symbols, assumed_funding)
    weights = Counter()
    calls = Counter()
    families = Counter()
    for request, weight in zip(plan.requests, plan.weights, strict=True):
        weights[request.route] += weight
        calls[request.route] += 1
        if request.route in FAMILIES:
            families[FAMILIES[request.route][0]] += 1
    return {"requests": len(plan.requests), "weight": plan.total_weight,
            "routes": {route: {"gets": calls[route], "weight": weights[route]} for route in calls},
            "families": dict(families)}


_TICK_LEDGER_DDL = (
    (
        "CREATE TABLE IF NOT EXISTS ticks (tick INTEGER PRIMARY KEY, day TEXT NOT NULL, "
        "state TEXT NOT NULL, cycles INTEGER NOT NULL, requests INTEGER NOT NULL, weight INTEGER NOT NULL)"
    ),
    "CREATE INDEX IF NOT EXISTS ticks_day ON ticks (day)",
    "CREATE TABLE IF NOT EXISTS field_claims (approval_id TEXT PRIMARY KEY, tick INTEGER NOT NULL)",
    (
        "CREATE TABLE IF NOT EXISTS alert_attempts (id INTEGER PRIMARY KEY, destination TEXT NOT NULL,"
        "card_id TEXT NOT NULL, card_digest TEXT NOT NULL, state TEXT NOT NULL, render TEXT,"
        "UNIQUE(destination,card_id,card_digest))"
    ),
    (
        "CREATE TABLE IF NOT EXISTS alert_events (destination TEXT NOT NULL, event_id TEXT NOT NULL,"
        "attempt INTEGER NOT NULL, PRIMARY KEY(destination,event_id))"
    ),
)


class TickLedger:
    """Reserve before invoking the scanner. Interrupted/unknown effects consume the slot."""

    def __init__(self, path):
        self.path = Path(path).absolute()
        secure_database(self.path)

    @contextmanager
    def transaction(self):
        with open_rw_sqlite(self.path, begin=True) as db:
            if self.path.name == RADAR_OPS_DOMAIN_DB:
                ensure_domain_schema(
                    db,
                    primary_app_id=RADAR_OPS_DOMAIN_APP_ID,
                    accepted_app_ids=(RADAR_OPS_DOMAIN_APP_ID,),
                    primary_user_version=RADAR_OPS_DOMAIN_USER_VERSION,
                    accepted_user_versions=(RADAR_OPS_DOMAIN_USER_VERSION,),
                    ddl=_TICK_LEDGER_DDL,
                    error_cls=ValueError,
                    error_code="RADAR_TICK_LEDGER_IDENTITY",
                )
            else:
                ensure_domain_schema(
                    db,
                    primary_app_id=APP_ID,
                    accepted_app_ids=(APP_ID,),
                    ddl=_TICK_LEDGER_DDL,
                    error_cls=ValueError,
                    error_code="RADAR_TICK_LEDGER_IDENTITY",
                )
            yield db

    def reserve(self, tick, cost, limits, *, skip=None, field_id=None):
        day = datetime.fromtimestamp(tick / 1000, UTC).date().isoformat()
        with self.transaction() as db:
            if field_id is not None and db.execute(
                "SELECT 1 FROM field_claims WHERE approval_id=?", (field_id,),
            ).fetchone():
                return "FIELD_APPROVAL_CONSUMED"
            latest = db.execute("SELECT max(tick) FROM ticks").fetchone()[0]
            if latest is not None and latest >= tick:
                return "ALREADY_PROCESSED" if latest == tick else "CLOCK_REGRESSION"
            charge = (0, 0, 0)
            state = skip
            if state is None:
                spend = db.execute(
                    "SELECT coalesce(sum(cycles),0),coalesce(sum(requests),0),coalesce(sum(weight),0) "
                    "FROM ticks WHERE day=?", (day,),
                ).fetchone()
                wanted = (1, cost["requests"], cost["weight"])
                if field_id is not None:
                    # Field grants one separately approved full-plan cycle. The
                    # debit remains visible to a later same-day recurrence cap.
                    state, charge = "RESERVED", wanted
                elif all(used + add <= cap for used, add, cap in zip(spend, wanted, limits, strict=True)):
                    state, charge = "RESERVED", wanted
                else:
                    state = "DAILY_BUDGET"
            db.execute("INSERT INTO ticks VALUES (?,?,?,?,?,?)", (tick, day, state, *charge))
            if field_id is not None:
                db.execute("INSERT INTO field_claims VALUES (?,?)", (field_id, tick))
            return state

    def reserve_alert(self, destination, card_id, card_digest, events):
        """Reserve semantic effects and the exact immutable outbox identity together."""
        with self.transaction() as db:
            fresh = [event for event in events if not db.execute(
                "SELECT 1 FROM alert_events WHERE destination=? AND event_id=?", (destination, event["id"]),
            ).fetchone()]
            if not fresh:
                return None, []
            previous = db.execute(
                "SELECT id FROM alert_attempts WHERE destination=? AND card_id=? AND card_digest=?",
                (destination, card_id, card_digest),
            ).fetchone()
            attempt = previous[0] if previous else db.execute(
                "INSERT INTO alert_attempts(destination,card_id,card_digest,state) VALUES (?,?,?,'RESERVED')",
                (destination, card_id, card_digest),
            ).lastrowid
            db.executemany("INSERT INTO alert_events VALUES (?,?,?)",
                           ((destination, event["id"], attempt) for event in fresh))
            return (None if previous else attempt), fresh

    def uncertain_alerts(self, destination):
        with self.transaction() as db:
            return db.execute(
                "SELECT id,card_id,card_digest FROM alert_attempts WHERE destination=? "
                "AND state IN ('RESERVED','UNKNOWN_DELIVERY') ORDER BY id", (destination,),
            ).fetchall()

    def finish_alert(self, attempt, state, render=None):
        with self.transaction() as db:
            db.execute(
                "UPDATE alert_attempts SET state=?,render=coalesce(?,render) WHERE id=? "
                "AND state IN ('RESERVED','UNKNOWN_DELIVERY')", (state, render, attempt),
            )
