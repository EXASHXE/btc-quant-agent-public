"""Read-only Hermes state.db execution and isolation evidence for QUANT V3.

The adapter is pinned to the observed Hermes schema version. It never creates,
updates, migrates, or repairs the Hermes database.
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from quant_transport.sqlite_util import open_readonly_sqlite

SUPPORTED_SCHEMA_VERSIONS = frozenset({35})
DEFAULT_STATE_DB = Path("/root/.hermes/state.db")
TIME_TOLERANCE_SECONDS = 2.0

_REQUIRED_COLUMNS = {
    "schema_version": {"version"},
    "sessions": {
        "id", "source", "session_key", "model", "billing_provider", "billing_base_url",
        "started_at", "ended_at", "tool_call_count", "api_call_count", "input_tokens", "output_tokens",
        "title_source",
    },
    "session_model_usage": {
        "session_id", "model", "billing_provider", "billing_base_url", "billing_mode", "task",
        "api_call_count", "input_tokens", "output_tokens", "reasoning_tokens", "cache_read_tokens",
        "cache_write_tokens", "estimated_cost_usd", "actual_cost_usd", "first_seen", "last_seen",
    },
    "messages": {"session_id", "role", "tool_name", "tool_call_id", "tool_calls", "timestamp"},
}

# A provider label is trusted only when its billing endpoint also matches an
# explicitly supported provider endpoint. Extend this table only with a
# source-backed provider/base-URL pair.
_PROVIDER_ENDPOINTS = {
    ("gemini", "generativelanguage.googleapis.com", "/v1beta"): "gemini",
    ("gemini", "generativelanguage.googleapis.com", "/v1"): "gemini",
    ("openai", "api.openai.com", "/v1"): "openai",
    ("anthropic", "api.anthropic.com", "/v1"): "anthropic",
    ("openrouter", "openrouter.ai", "/api/v1"): "openrouter",
    ("deepseek", "api.deepseek.com", "/v1"): "deepseek",
}


class HermesStateEvidenceError(ValueError):
    """A bounded evidence failure with non-sensitive metrics for the review ledger."""

    def __init__(self, reason: str, metrics: dict | None = None):
        super().__init__(reason)
        self.reason = reason
        self.metrics = dict(metrics or {})


def _finite_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _counter(value, field):
    if type(value) is not int or value < 0 or value >= 2**63:
        raise HermesStateEvidenceError("STATE_DB_USAGE_INVALID", {"invalid_usage_field": field})
    return value


def _optional_counter(value, field):
    return 0 if value is None else _counter(value, field)


def _cost(value, field):
    if value is None:
        return 0.0
    if not _finite_number(value) or value < 0:
        raise HermesStateEvidenceError("STATE_DB_COST_INVALID", {"invalid_cost_field": field})
    return float(value)


def map_billing_provider(billing_provider, billing_base_url):
    """Return a canonical provider only for an explicit provider + endpoint pair."""
    if type(billing_provider) is not str or type(billing_base_url) is not str:
        return None
    try:
        parsed = urlsplit(billing_base_url)
    except ValueError:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or port not in (None, 443)):
        return None
    host = parsed.hostname.lower().rstrip(".")
    path = parsed.path.rstrip("/") or "/"
    return _PROVIDER_ENDPOINTS.get((billing_provider.strip().lower(), host, path))


def _event_counts(events, run_id):
    if type(events) is not list or not events:
        raise HermesStateEvidenceError("RUN_EVENTS_UNATTESTED", {"events_verified": False})
    names = []
    for seq, event in enumerate(events):
        if (type(event) is not dict or event.get("run_id") != run_id
                or type(event.get("event")) is not str
                or type(event.get("seq")) is not int or event["seq"] != seq):
            raise HermesStateEvidenceError("RUN_EVENTS_UNATTESTED", {"events_verified": False})
        names.append(event["event"])
    if "replay.truncated" in names or names[-1] != "run.completed" or names.count("run.completed") != 1:
        raise HermesStateEvidenceError("RUN_EVENTS_UNATTESTED", {"events_verified": False})
    tool_count = sum(name.startswith(("tool.", "subagent.")) for name in names)
    approval_count = sum(name.startswith(("approval.", "clarify.")) for name in names)
    return tool_count, approval_count, names


class HermesStateDBEvidenceReader:
    """Read-only verifier for a completed Hermes Runs session.

    `read_session_usage` verifies physical-session identity, DB schema, usage
    provenance, timestamps and the sessions/usage cross-check. `verify_execution`
    additionally requires a complete Runs event replay proving no tool or
    approval activity for this run.
    """

    def __init__(self, path: str | Path = DEFAULT_STATE_DB, *, timeout: float = 0.5):
        self.path = Path(path)
        self.timeout = timeout

    @contextmanager
    def _connect(self):
        path = self.path
        if not path.is_absolute() or path.is_symlink() or not path.is_file():
            raise HermesStateEvidenceError("STATE_DB_UNAVAILABLE")
        try:
            resolved = path.resolve(strict=True)
            if resolved != path:
                raise HermesStateEvidenceError("STATE_DB_PATH_UNTRUSTED")
            with open_readonly_sqlite(
                resolved, timeout=self.timeout, row_factory=sqlite3.Row, begin=True,
                busy_timeout_ms=max(1, int(self.timeout * 1000)),
                error_cls=HermesStateEvidenceError, error_code="STATE_DB_NOT_READ_ONLY",
            ) as db:
                yield db
        except HermesStateEvidenceError:
            raise
        except (OSError, ValueError, sqlite3.Error):
            raise HermesStateEvidenceError("STATE_DB_UNAVAILABLE") from None

    @staticmethod
    def _schema_version(db):
        try:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not set(_REQUIRED_COLUMNS) <= tables:
                raise HermesStateEvidenceError("STATE_DB_SCHEMA_UNSUPPORTED")
            for table, required in _REQUIRED_COLUMNS.items():
                columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
                if not required <= columns:
                    raise HermesStateEvidenceError("STATE_DB_SCHEMA_UNSUPPORTED", {"schema_table": table})
            rows = db.execute("SELECT version FROM schema_version").fetchall()
            if len(rows) != 1 or type(rows[0][0]) is not int:
                raise HermesStateEvidenceError("STATE_DB_SCHEMA_UNSUPPORTED")
            version = rows[0][0]
            if version not in SUPPORTED_SCHEMA_VERSIONS:
                raise HermesStateEvidenceError("STATE_DB_SCHEMA_UNSUPPORTED", {"schema_version": version})
            return version
        except HermesStateEvidenceError:
            raise
        except sqlite3.Error:
            raise HermesStateEvidenceError("STATE_DB_SCHEMA_UNSUPPORTED") from None

    @staticmethod
    def _timestamp_window(value, created_at, updated_at, field):
        if not _finite_number(value) or value <= 0:
            raise HermesStateEvidenceError("STATE_DB_TIME_INVALID", {"timestamp_field": field})
        if (value < created_at - TIME_TOLERANCE_SECONDS
                or value > updated_at + TIME_TOLERANCE_SECONDS):
            raise HermesStateEvidenceError("STATE_DB_TIME_WINDOW_MISMATCH", {"timestamp_field": field})

    @staticmethod
    def _message_activity(db, session_id):
        tool_messages = 0
        approval_messages = 0
        user_messages = 0
        assistant_messages = 0
        for row in db.execute(
            "SELECT role,tool_name,tool_call_id,tool_calls FROM messages WHERE session_id=?",
            (session_id,),
        ):
            role = row["role"]
            user_messages += role == "user"
            assistant_messages += role == "assistant"
            if role in {"approval", "approval_request", "approval_response"}:
                approval_messages += 1
            if role == "tool" or row["tool_name"] is not None or row["tool_call_id"] is not None:
                tool_messages += 1
            raw = row["tool_calls"]
            if raw not in (None, "", "[]"):
                try:
                    calls = json.loads(raw) if isinstance(raw, str) else raw
                except (TypeError, ValueError):
                    raise HermesStateEvidenceError("STATE_DB_TOOL_EVIDENCE_UNPARSEABLE") from None
                if calls:
                    tool_messages += len(calls) if type(calls) is list else 1
        return tool_messages, approval_messages, user_messages, assistant_messages

    def read_session_usage(
        self, *, run_id, session_id, run_created_at, run_updated_at,
        runtime_provider=None, runtime_model=None,
    ):
        """Read and reconcile usage without claiming the Runs event stream was verified."""
        if (type(run_id) is not str or not run_id.startswith("run_")
                or type(session_id) is not str or not session_id):
            raise HermesStateEvidenceError("PHYSICAL_SESSION_ID_MISSING")
        if session_id != run_id:
            raise HermesStateEvidenceError("SESSION_REUSE_DETECTED", {
                "run_id": run_id, "physical_session_id": session_id,
            })
        if (not _finite_number(run_created_at) or not _finite_number(run_updated_at)
                or run_created_at <= 0 or run_updated_at < run_created_at):
            raise HermesStateEvidenceError("RUN_TIME_WINDOW_UNATTESTED")

        with self._connect() as db:
            try:
                version = self._schema_version(db)
                session = db.execute("""SELECT id,source,session_key,model,billing_provider,billing_base_url,
                    started_at,ended_at,tool_call_count,api_call_count,input_tokens,output_tokens,title_source
                    FROM sessions WHERE id=?""", (session_id,)).fetchone()
                if session is None or session["source"] != "api_server":
                    raise HermesStateEvidenceError("STATE_DB_SESSION_MISSING")
                if not isinstance(session["session_key"], str) or not session["session_key"]:
                    raise HermesStateEvidenceError("STATE_DB_SESSION_KEY_MISSING")
                if db.execute("SELECT COUNT(*) FROM sessions WHERE session_key=?", (session["session_key"],)).fetchone()[0] != 1:
                    raise HermesStateEvidenceError("SESSION_REUSE_DETECTED")
                self._timestamp_window(session["started_at"], run_created_at, run_updated_at, "sessions.started_at")
                if session["ended_at"] is not None:
                    self._timestamp_window(session["ended_at"], run_created_at, run_updated_at, "sessions.ended_at")

                rows = db.execute("""SELECT model,billing_provider,billing_base_url,billing_mode,task,
                    api_call_count,input_tokens,output_tokens,reasoning_tokens,cache_read_tokens,cache_write_tokens,
                    estimated_cost_usd,actual_cost_usd,first_seen,last_seen
                    FROM session_model_usage WHERE session_id=? ORDER BY task,model,billing_provider,billing_base_url""",
                    (session_id,),
                ).fetchall()
                if not rows:
                    raise HermesStateEvidenceError("STATE_DB_USAGE_MISSING")
                main = [row for row in rows if row["task"] == ""]
                if not main:
                    raise HermesStateEvidenceError("STATE_DB_MAIN_USAGE_MISSING")
                identities = {(row["model"], row["billing_provider"], row["billing_base_url"]) for row in main}
                if len(identities) != 1:
                    raise HermesStateEvidenceError("STATE_DB_IDENTITY_AMBIGUOUS")
                model, billing_provider, billing_base_url = next(iter(identities))
                provider = map_billing_provider(billing_provider, billing_base_url)
                if provider is None:
                    raise HermesStateEvidenceError("BILLING_PROVIDER_ENDPOINT_UNMAPPED")
                if type(model) is not str or not model or len(model) > 128:
                    raise HermesStateEvidenceError("STATE_DB_MODEL_UNATTESTED")
                for field, expected in (("model", model), ("billing_provider", billing_provider),
                                        ("billing_base_url", billing_base_url)):
                    value = session[field]
                    if value not in (None, "", expected):
                        raise HermesStateEvidenceError("STATE_DB_IDENTITY_CONFLICT", {"identity_field": field})
                if runtime_provider is not None or runtime_model is not None:
                    if not runtime_provider or not runtime_model:
                        raise HermesStateEvidenceError("RUNTIME_IDENTITY_PARTIAL")
                    if runtime_provider != provider or runtime_model != model:
                        raise HermesStateEvidenceError("RUNTIME_STATE_IDENTITY_CONFLICT")
                    identity_reason = "MATCHED_RUNS_RUNTIME_AND_STATE_DB"
                else:
                    identity_reason = "RECOVERED_FROM_UNIQUE_STATE_DB_USAGE"

                sums = {key: 0 for key in ("api_call_count", "input_tokens", "output_tokens")}
                for row in main:
                    for key in sums:
                        sums[key] += _counter(row[key], key)
                    self._timestamp_window(row["first_seen"], run_created_at, run_updated_at, "usage.first_seen")
                    self._timestamp_window(row["last_seen"], run_created_at, run_updated_at, "usage.last_seen")
                    if row["last_seen"] < row["first_seen"]:
                        raise HermesStateEvidenceError("STATE_DB_TIME_INVALID", {"timestamp_field": "usage.last_seen"})
                if sums["api_call_count"] < 1:
                    raise HermesStateEvidenceError("STATE_DB_MAIN_USAGE_MISSING")
                for key, expected_count in sums.items():
                    if _counter(session[key], "sessions." + key) != expected_count:
                        raise HermesStateEvidenceError("STATE_DB_SESSION_USAGE_MISMATCH", {"usage_field": key})

                observed_at = time.time()
                task_totals = {}
                total = {key: 0 for key in (
                    "api_call_count", "input_tokens", "output_tokens", "reasoning_tokens",
                    "cache_read_tokens", "cache_write_tokens",
                )}
                costs = {"estimated_cost_usd": 0.0, "actual_cost_usd": 0.0}
                main_totals = dict(total) | dict(costs)
                total_cost_usd = 0.0
                actual_cost_used = False
                estimated_cost_used = False
                for row in rows:
                    task = row["task"] or "main"
                    target = main_totals if row["task"] == "" else task_totals.setdefault(task, {
                        **{key: 0 for key in total}, **{key: 0.0 for key in costs}, "models": [],
                    })
                    for key in total:
                        amount = _optional_counter(row[key], key) if key in {"reasoning_tokens", "cache_read_tokens", "cache_write_tokens"} else _counter(row[key], key)
                        target[key] += amount
                        total[key] += amount
                    for key in costs:
                        amount = _cost(row[key], key)
                        target[key] += amount
                        costs[key] += amount
                    actual_amount = _cost(row["actual_cost_usd"], "actual_cost_usd")
                    estimated_amount = _cost(row["estimated_cost_usd"], "estimated_cost_usd")
                    if actual_amount > 0:
                        total_cost_usd += actual_amount
                        actual_cost_used = True
                    else:
                        total_cost_usd += estimated_amount
                        estimated_cost_used = True
                    if row["task"] != "":
                        model_record = {
                            "model": row["model"], "billing_provider": row["billing_provider"],
                            "billing_base_url": row["billing_base_url"],
                        }
                        if model_record not in target["models"]:
                            target["models"].append(model_record)
                    usage_end = max(run_updated_at, observed_at) if row["task"] == "title_generation" else run_updated_at
                    self._timestamp_window(row["first_seen"], run_created_at, usage_end, "usage.first_seen")
                    self._timestamp_window(row["last_seen"], run_created_at, usage_end, "usage.last_seen")
                    if row["last_seen"] < row["first_seen"]:
                        raise HermesStateEvidenceError("STATE_DB_TIME_INVALID", {"timestamp_field": "usage.last_seen"})

                tool_messages, approval_messages, user_messages, assistant_messages = self._message_activity(db, session_id)
                tool_call_count = _counter(session["tool_call_count"], "sessions.tool_call_count")
                if user_messages != 1 or assistant_messages != 1:
                    raise HermesStateEvidenceError("SESSION_REUSE_DETECTED", {
                        "physical_session_id": session_id,
                        "user_message_count": user_messages,
                        "assistant_message_count": assistant_messages,
                        "tool_call_count": tool_call_count,
                        "api_call_count": total["api_call_count"],
                        "input_tokens": total["input_tokens"],
                        "output_tokens": total["output_tokens"],
                        "total_tokens": total["input_tokens"] + total["output_tokens"],
                        "auxiliary_usage": task_totals,
                        "estimated_total_cost_usd": costs["estimated_cost_usd"],
                        "actual_total_cost_usd": costs["actual_cost_usd"],
                        "total_cost_usd": total_cost_usd,
                        "total_cost_basis": ("MIXED" if actual_cost_used and estimated_cost_used
                                             else "ACTUAL" if actual_cost_used else "ESTIMATED"),
                    })
                metrics = {
                    "state_db_schema_version": version,
                    "physical_session_id": session_id,
                    "provider_executed": provider,
                    "model_executed": model,
                    "identity_verified": True,
                    "identity_verification_reason": identity_reason,
                    "execution_provenance": "HERMES_STATE_DB_SESSION_MODEL_USAGE",
                    "input_tokens": total["input_tokens"],
                    "output_tokens": total["output_tokens"],
                    "total_tokens": total["input_tokens"] + total["output_tokens"],
                    "input_tokens_scope": "HERMES_SESSION",
                    "output_tokens_scope": "HERMES_SESSION",
                    "main_usage": main_totals,
                    "auxiliary_usage": task_totals,
                    "title_source": session["title_source"],
                    "usage_observed_at": observed_at,
                    "auxiliary_accounting_status": (
                        "FINAL" if session["title_source"] == "llm"
                        and task_totals.get("title_generation", {}).get("api_call_count", 0) > 0
                        else "PENDING_AT_OBSERVATION" if session["title_source"] == "llm"
                        else "DERIVED_OR_UNAVAILABLE" if session["title_source"] == "derived"
                        else "UNAVAILABLE"
                    ),
                    "main_api_call_count": main_totals["api_call_count"],
                    "auxiliary_api_call_count": sum(v["api_call_count"] for v in task_totals.values()),
                    "auxiliary_input_tokens": sum(v["input_tokens"] for v in task_totals.values()),
                    "auxiliary_output_tokens": sum(v["output_tokens"] for v in task_totals.values()),
                    "estimated_total_cost_usd": costs["estimated_cost_usd"],
                    "actual_total_cost_usd": costs["actual_cost_usd"],
                    "total_cost_usd": total_cost_usd,
                    "total_cost_basis": ("MIXED" if actual_cost_used and estimated_cost_used
                                         else "ACTUAL" if actual_cost_used else "ESTIMATED"),
                    "tool_call_count": tool_call_count,
                    "tool_message_count": tool_messages,
                    "approval_message_count": approval_messages,
                    "user_message_count": user_messages,
                    "assistant_message_count": assistant_messages,
                    "isolation_verified": False,
                }
                return metrics
            except HermesStateEvidenceError:
                raise
            except (OSError, sqlite3.Error, TypeError, ValueError, KeyError):
                raise HermesStateEvidenceError("STATE_DB_READ_FAILED") from None

    def verify_execution(self, *, run_id, session_id, run_created_at, run_updated_at,
                         runtime_provider=None, runtime_model=None, events=None):
        metrics = self.read_session_usage(
            run_id=run_id, session_id=session_id, run_created_at=run_created_at,
            run_updated_at=run_updated_at, runtime_provider=runtime_provider, runtime_model=runtime_model,
        )
        try:
            tool_events, approval_events, names = _event_counts(events, run_id)
        except HermesStateEvidenceError as error:
            raise HermesStateEvidenceError(error.reason, metrics | error.metrics | {
                "events_verified": False, "isolation_verified": False,
            }) from None
        if metrics["tool_call_count"] or metrics["tool_message_count"] or tool_events:
            raise HermesStateEvidenceError("TOOL_CALLS_PRESENT", metrics | {
                "tool_event_count": tool_events, "approval_event_count": approval_events,
                "events_verified": True,
            })
        if metrics["approval_message_count"] or approval_events:
            raise HermesStateEvidenceError("APPROVAL_INTERVENED", metrics | {
                "tool_event_count": tool_events, "approval_event_count": approval_events,
                "events_verified": True,
            })
        metrics.update({
            "tool_event_count": tool_events,
            "approval_event_count": approval_events,
            "events_verified": True,
            "run_event_count": len(names),
            "isolation_verified": True,
            "execution_provenance": "HERMES_RUNS_EVENTS_AND_STATE_DB_SCHEMA_35",
        })
        return metrics
