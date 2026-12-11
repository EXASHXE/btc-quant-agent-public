"""Bounded local cycle telemetry with no account, credential, or delivery payloads."""

import json
from collections import Counter
from contextlib import nullcontext
from dataclasses import asdict, astuple, dataclass, fields
from pathlib import Path

from quant_transport.budget import APP_ID as PUBLIC_LEDGER_ID
from quant_transport.budget import secure_database
from quant_transport.sqlite_util import (
    RADAR_OPS_DOMAIN_APP_ID,
    RADAR_OPS_DOMAIN_DB,
    RADAR_OPS_DOMAIN_USER_VERSION,
    ensure_domain_schema,
    open_rw_sqlite,
    sqlite_table_exists,
)

from .collection_planner import CACHE_MODES
from .monitoring_contracts import utc_milliseconds
from .review_storage import review_db

_APP_ID = 0x51573254
_ACCEPTED_APP_IDS = (_APP_ID, RADAR_OPS_DOMAIN_APP_ID)
_RUNTIME_CYCLES_DDL = (
    """CREATE TABLE IF NOT EXISTS runtime_cycles (
        id INTEGER PRIMARY KEY, cycle_utc TEXT NOT NULL, duration_ms INTEGER NOT NULL,
        requests_used INTEGER, weight_used INTEGER, cache_mode TEXT NOT NULL,
        proxy_breaker_state TEXT NOT NULL, event_bus_depth INTEGER, event_bus_oldest_age_s INTEGER,
        llm_calls_used INTEGER, delivery_outcomes_json TEXT NOT NULL, host_mem_available_mib INTEGER
    )""",
)
DEFAULT_RETENTION = 512
_MAX_RETENTION = 4096
BREAKERS = ("CLOSED", "OPEN", "HALF_OPEN", "DISABLED", "UNKNOWN")
DELIVERY_STATES = frozenset({
    "NOT_ATTEMPTED", "APPROVAL_CHANGED", "SUPPRESSED_DUPLICATE_EFFECT",
    "SENT", "ALREADY_SENT", "FAILED", "UNKNOWN_DELIVERY",
})


@dataclass(frozen=True, slots=True)
class CycleTelemetry:
    cycle_utc: str
    duration_ms: int
    requests_used: int | None
    weight_used: int | None
    cache_mode: str
    proxy_breaker_state: str
    event_bus_depth: int | None
    event_bus_oldest_age_s: int | None
    llm_calls_used: int | None
    delivery_outcomes_json: str
    host_mem_available_mib: int | None

    def __post_init__(self):
        utc_milliseconds(self.cycle_utc)
        if self.cache_mode not in CACHE_MODES or self.proxy_breaker_state not in BREAKERS:
            raise ValueError("TELEMETRY_STATE")
        if any(value is not None and (type(value) is not int or not 0 <= value < 2**63) for value in (
            self.duration_ms, self.requests_used, self.weight_used, self.event_bus_depth,
            self.event_bus_oldest_age_s, self.llm_calls_used, self.host_mem_available_mib,
        )) or self.duration_ms is None:
            raise ValueError("TELEMETRY_METRIC")
        outcomes = json.loads(self.delivery_outcomes_json)
        if (type(outcomes) is not dict or not outcomes.keys() <= DELIVERY_STATES
                or any(type(value) is not int or not 1 <= value <= 1024 for value in outcomes.values())):
            raise ValueError("TELEMETRY_DELIVERY_OUTCOMES")


@dataclass(frozen=True, slots=True)
class RuntimeTelemetryViewV1:
    """Operational measurements only. Null counters are unavailable, including absent debits."""

    cycle: CycleTelemetry

    def to_json_object(self):
        data = asdict(self.cycle)
        data["delivery_outcomes"] = json.loads(data.pop("delivery_outcomes_json"))
        return {
            "schema": "RUNTIME_TELEMETRY_VIEW_V1",
            "timing_sources": {"cycle_utc": "UTC_SCHEDULE_TICK", "duration_ms": "LOCAL_MONOTONIC"},
            "provider_latency_ms": None,
            "provider_token_usage": None,
            **data,
        }

    @classmethod
    def read_recent(cls, path, *, limit=50):
        """Read newest first without initializing a database or changing retention."""
        if type(limit) is not int or not 1 <= limit <= DEFAULT_RETENTION:
            raise ValueError("TELEMETRY_VIEW_LIMIT")
        path = Path(path)
        if not path.exists() and not path.is_symlink():
            return ()
        columns = ", ".join(field.name for field in fields(CycleTelemetry))
        with review_db(path, _APP_ID, accepted_app_ids=_ACCEPTED_APP_IDS) as db:
            if not sqlite_table_exists(db, "runtime_cycles"):
                return ()
            return tuple(cls(CycleTelemetry(*row)) for row in db.execute(
                f"SELECT {columns} FROM runtime_cycles ORDER BY id DESC LIMIT ?", (limit,),
            ))


def _collection_outcome(cycle, window, windows, public):
    requests, weight = cycle["requests_used"], cycle["weight_used"]
    if requests is None or weight is None:
        return "COUNTERS_UNAVAILABLE"
    if requests == 0:
        return "SKIPPED_ZERO_REQUESTS" if weight == 0 else "UNCONFIRMED"
    if public is None:
        return "UNCONFIRMED"

    start, end = window
    runs = public.execute(
        "SELECT id, state, started_ms FROM runs WHERE stage='S3_PLAN_A' "
        "AND origin='PERSONAL_TRANSPORT_V3' AND started_ms BETWEEN ? AND ? LIMIT 2",
        (start, end),
    ).fetchall()
    if len(runs) > 1:
        return "AMBIGUOUS"
    if not runs:
        return "UNCONFIRMED"
    scan, state, started = runs[0]
    if sum(lo <= started <= hi for lo, hi in windows) > 1:
        return "AMBIGUOUS"
    spend = public.execute("SELECT count(*), coalesce(sum(weight),0) FROM debits WHERE scan=?",
                           (scan,)).fetchone()
    if tuple(spend) != (requests, weight):
        return "UNCONFIRMED"
    if state in {"FAILED", "ABANDONED", "CLAIMED", "PUBLISH_PENDING"}:
        return "INCOMPLETE"
    publication = public.execute(
        """SELECT json_extract(durable_stamp,'$.wall_ms'), json_extract(payload,'$.collection.mode'),
                  json_extract(payload,'$.attempts'), json_extract(payload,'$.total_weight'),
                  json_type(payload,'$.collection.reused'), json_array_length(payload,'$.collection.reused')
           FROM publications WHERE scan=? AND visible_ms>0 AND json_valid(payload) AND json_valid(durable_stamp)""",
        (scan,),
    ).fetchone()
    if state == "COMPLETE" and publication is not None:
        wall_ms, mode, attempts, total, refs_type, reused = publication
        if (type(wall_ms) is int and started <= wall_ms <= end
                and wall_ms - started <= cycle["duration_ms"] + 1
                and (attempts, total) == (requests, weight)
                and mode in CACHE_MODES and mode == cycle["cache_mode"]
                and refs_type == "array" and (mode == "FULL_FALLBACK" or reused > 0)):
            return mode
    return "UNCONFIRMED"


def read_operational_summary(path, public_path, *, limit=50):
    """Read newest ticks with independently corroborated collection outcomes.

    Only the matching live Plan A ledger is relevant. FULL_FALLBACK is a
    scan-level mode and can include partially reused frames.
    """
    if type(limit) is not int or not 1 <= limit <= DEFAULT_RETENTION:
        raise ValueError("TELEMETRY_VIEW_LIMIT")
    path, public_path = Path(path), Path(public_path)
    if not path.exists() and not path.is_symlink():
        return ()
    with review_db(path, _APP_ID, accepted_app_ids=_ACCEPTED_APP_IDS) as db:
        if not sqlite_table_exists(db, "runtime_cycles"):
            return ()
        # Include all retained ticks when checking ambiguity, even for limit=1.
        cycles = db.execute(
            """SELECT cycle_utc, duration_ms, requests_used, weight_used, cache_mode
               FROM runtime_cycles ORDER BY id DESC LIMIT ?""", (_MAX_RETENTION,),
        ).fetchall()
    # Dispatch starts 15–45 s after the UTC tick. The recorded monotonic
    # duration is truncated to milliseconds, giving an outer matching window.
    windows = []
    for row in cycles:
        tick = utc_milliseconds(row["cycle_utc"])
        windows.append((tick + 15_000, tick + 45_000 + row["duration_ms"] + 1))
    ledger = (review_db(public_path, PUBLIC_LEDGER_ID) if public_path.exists() or public_path.is_symlink()
              else nullcontext(None))
    with ledger as public:
        return tuple({"cycle_utc": row["cycle_utc"], "requests_used": row["requests_used"],
                      "weight_used": row["weight_used"], "outcome": _collection_outcome(row, window, windows, public)}
                     for row, window in zip(cycles[:limit], windows))


def delivery_counts(entries):
    states = (entry.get("state") for entry in entries)
    return json.dumps(dict(Counter(state if state in DELIVERY_STATES else "UNKNOWN_DELIVERY" for state in states)),
                      sort_keys=True, separators=(",", ":"))


def mem_available_mib():
    try:
        with Path("/proc/meminfo").open() as source:
            for line in source:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


class RuntimeTelemetry:
    def __init__(self, path, *, retention=DEFAULT_RETENTION):
        if type(retention) is not int or not 1 <= retention <= _MAX_RETENTION:
            raise ValueError("TELEMETRY_RETENTION")
        self.path = Path(path).absolute()
        self.retention = retention
        secure_database(self.path)

    def record(self, cycle: CycleTelemetry):
        with open_rw_sqlite(
            self.path,
            mode="rw",
            timeout=3,
            synchronous="FULL",
            require_delete_journal=True,
            begin="IMMEDIATE",
            error_cls=ValueError,
            error_code="TELEMETRY_JOURNAL",
        ) as db:
            if self.path.name == RADAR_OPS_DOMAIN_DB:
                ensure_domain_schema(
                    db,
                    primary_app_id=RADAR_OPS_DOMAIN_APP_ID,
                    accepted_app_ids=(RADAR_OPS_DOMAIN_APP_ID,),
                    primary_user_version=RADAR_OPS_DOMAIN_USER_VERSION,
                    accepted_user_versions=(RADAR_OPS_DOMAIN_USER_VERSION,),
                    ddl=_RUNTIME_CYCLES_DDL,
                    error_cls=ValueError,
                    error_code="TELEMETRY_IDENTITY",
                )
            else:
                ensure_domain_schema(
                    db,
                    primary_app_id=_APP_ID,
                    accepted_app_ids=_ACCEPTED_APP_IDS,
                    ddl=_RUNTIME_CYCLES_DDL,
                    error_cls=ValueError,
                    error_code="TELEMETRY_IDENTITY",
                )
            db.execute("INSERT INTO runtime_cycles VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?)", astuple(cycle))
            db.execute("DELETE FROM runtime_cycles WHERE id <= (SELECT id FROM runtime_cycles ORDER BY id DESC "
                       "LIMIT 1 OFFSET ?)", (self.retention,))
