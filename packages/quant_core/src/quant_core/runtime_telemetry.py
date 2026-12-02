"""Bounded local cycle telemetry with no account, credential, or delivery payloads."""

from collections import Counter
from contextlib import closing
from dataclasses import asdict, astuple, dataclass, fields
import json
from pathlib import Path
import sqlite3

from quant_transport.budget import secure_database

from .collection_planner import CACHE_MODES
from .monitoring_contracts import utc_milliseconds
from .review_storage import review_db

_APP_ID = 0x51573254
DEFAULT_RETENTION = 512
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
        with review_db(path, _APP_ID) as db:
            return tuple(cls(CycleTelemetry(*row)) for row in db.execute(
                f"SELECT {columns} FROM runtime_cycles ORDER BY id DESC LIMIT ?", (limit,),
            ))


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
        if type(retention) is not int or not 1 <= retention <= 4096:
            raise ValueError("TELEMETRY_RETENTION")
        self.path = Path(path).absolute()
        self.retention = retention
        secure_database(self.path)

    def record(self, cycle: CycleTelemetry):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=3)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA synchronous=FULL")
            if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise ValueError("TELEMETRY_JOURNAL")
            db.execute("BEGIN IMMEDIATE")
            identity = db.execute("PRAGMA application_id").fetchone()[0]
            if identity == 0 and db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None:
                db.execute("""CREATE TABLE runtime_cycles (
                    id INTEGER PRIMARY KEY, cycle_utc TEXT NOT NULL, duration_ms INTEGER NOT NULL,
                    requests_used INTEGER, weight_used INTEGER, cache_mode TEXT NOT NULL,
                    proxy_breaker_state TEXT NOT NULL, event_bus_depth INTEGER, event_bus_oldest_age_s INTEGER,
                    llm_calls_used INTEGER, delivery_outcomes_json TEXT NOT NULL, host_mem_available_mib INTEGER
                )""")
                db.execute(f"PRAGMA application_id={_APP_ID}")
            elif identity != _APP_ID:
                raise ValueError("TELEMETRY_IDENTITY")
            db.execute("INSERT INTO runtime_cycles VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?)", astuple(cycle))
            db.execute("DELETE FROM runtime_cycles WHERE id <= (SELECT id FROM runtime_cycles ORDER BY id DESC "
                       "LIMIT 1 OFFSET ?)", (self.retention,))
