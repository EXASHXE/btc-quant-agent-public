from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from quant_agent_bridge.event_advisory import (
    BackendReply,
    NativeHermesAdvisoryBackend,
    estimate_tokens,
)
from quant_agent_bridge.event_llm_gate import EventAdvisoryPolicy
from quant_agent_bridge.hermes_runs_client import (
    RunsError,
    make_advisory_request,
    run_advisory_request,
)
from quant_agent_bridge.hermes_state_evidence import (
    HermesStateDBEvidenceReader,
    HermesStateEvidenceError,
    map_billing_provider,
)
from quant_agent_bridge.publication_manifest import PublicationManifestStore

RUN_ID = "run_" + "a" * 32
MODEL = "gemini-4-hydrogen"
BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


def make_state_db(path: Path, *, schema_version=35, tool_count=0, extra_messages=False,
                  first_seen=100.2, include_main=True, endpoint=BASE_URL):
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE schema_version(version INTEGER NOT NULL);
        CREATE TABLE sessions(
            id TEXT PRIMARY KEY, source TEXT NOT NULL, session_key TEXT NOT NULL,
            model TEXT, billing_provider TEXT, billing_base_url TEXT,
            started_at REAL, ended_at REAL, tool_call_count INTEGER NOT NULL,
            api_call_count INTEGER NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
            title_source TEXT
        );
        CREATE TABLE session_model_usage(
            session_id TEXT NOT NULL, model TEXT, billing_provider TEXT, billing_base_url TEXT,
            billing_mode TEXT, task TEXT NOT NULL, api_call_count INTEGER NOT NULL,
            input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
            reasoning_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER,
            estimated_cost_usd REAL, actual_cost_usd REAL, first_seen REAL, last_seen REAL
        );
        CREATE TABLE messages(
            session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT,
            tool_name TEXT, tool_call_id TEXT, tool_calls TEXT, timestamp REAL
        );
    """)
    db.execute("INSERT INTO schema_version VALUES (?)", (schema_version,))
    db.execute("""INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
        RUN_ID, "api_server", "agent:main:api_server:dm:" + RUN_ID,
        MODEL, "gemini", endpoint, 100.0, 101.0, tool_count, 1, 450, 80, "llm",
    ))
    if include_main:
        db.execute("""INSERT INTO session_model_usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
            RUN_ID, MODEL, "gemini", endpoint, "standard", "", 1,
            450, 80, 20, 0, 0, 0.0005, 0.0, first_seen, 100.8,
        ))
    db.execute("""INSERT INTO session_model_usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
        RUN_ID, "gemini-2.0-flash", "gemini", endpoint, "standard", "title_generation", 1,
        50, 20, 0, 0, 0, 0.0001, 0.0, 100.3, 100.7,
    ))
    db.execute("INSERT INTO messages(session_id,role,content,timestamp) VALUES (?,?,?,?)",
               (RUN_ID, "user", "{}", 100.1))
    db.execute("INSERT INTO messages(session_id,role,content,timestamp) VALUES (?,?,?,?)",
               (RUN_ID, "assistant", "{}", 100.9))
    if extra_messages:
        db.execute("INSERT INTO messages(session_id,role,content,timestamp) VALUES (?,?,?,?)",
                   (RUN_ID, "user", "{}", 100.95))
        db.execute("INSERT INTO messages(session_id,role,content,timestamp) VALUES (?,?,?,?)",
                   (RUN_ID, "assistant", "{}", 100.99))
    if tool_count:
        db.execute("""INSERT INTO messages(session_id,role,content,tool_name,tool_call_id,tool_calls,timestamp)
                      VALUES (?,?,?,?,?,?,?)""",
                   (RUN_ID, "tool", "{}", "read_file", "call-1", None, 100.6))
    db.commit()
    db.close()
    return path


def run_events(run_id=RUN_ID, *, intervening=()):
    names = ("run.created", *intervening, "run.completed")
    return [{"event": name, "run_id": run_id, "seq": seq} for seq, name in enumerate(names)]


class FakeRunsClient:
    def __init__(self, *, events=None, runtime=True, model=MODEL, session_id=RUN_ID, events_error=False):
        self._events = run_events() if events is None else events
        self._runtime = {"provider": "gemini", "model": model} if runtime else {}
        self._session_id = session_id
        self._events_error = events_error

    def start(self, request, *, deadline):
        self.request = request
        return RUN_ID

    def status(self, run_id, *, deadline):
        return {
            "run_id": run_id, "status": "completed", "object": "hermes.run",
            "session_id": self._session_id, "runtime": self._runtime,
            "created_at": 100.0, "updated_at": 101.0,
            "output": json.dumps({"result": "offline fixture"}),
        }

    def events(self, run_id, *, deadline):
        if self._events_error:
            raise RunsError("RUNS_EVENTS_UNATTESTED")
        return self._events, sha256(b"fixture-events").hexdigest()

    def stop(self, run_id, *, deadline):
        return "STOP_REQUESTED"


def test_request_and_session_token_scopes_are_separate():
    policy = EventAdvisoryPolicy(max_input_tokens=4096, max_output_tokens=512,
                                 max_hermes_session_tokens=32_768)
    reply = BackendReply(
        output=b"{}", input_tokens=18_000, output_tokens=2_000,
        input_tokens_scope="HERMES_SESSION", output_tokens_scope="HERMES_SESSION",
        total_tokens=20_000, visible_output_tokens=10,
    )
    assert policy.reply_budget_reason(reply, request_input_max=4096, visible_output_max=512) is None
    assert policy.max_hermes_session_tokens == 32_768
    session_input_limited = replace(policy, max_hermes_session_input_tokens=16_000)
    assert session_input_limited.reply_budget_reason(reply) == "HERMES_SESSION_INPUT_TOKEN_BUDGET"
    assert policy.reply_budget_reason(replace(reply, total_tokens=32_769)) == "HERMES_SESSION_TOKEN_BUDGET"
    request_scoped = replace(reply, input_tokens_scope="REQUEST", input_tokens=4097,
                             output_tokens_scope="VISIBLE")
    assert policy.reply_budget_reason(request_scoped, request_input_max=4096) == "INPUT_TOKEN_BUDGET"


def test_native_backend_preflight_includes_exact_instruction_overhead():
    calls = []

    def invoke(prompt, **kwargs):
        calls.append(prompt)
        return BackendReply(b"{}", model_executed=kwargs["model_requested"])

    invoke.input_overhead = 100
    backend = NativeHermesAdvisoryBackend(invoke)
    prompt = b"a" * 120
    with pytest.raises(ValueError):
        backend.generate(prompt, model_requested=MODEL,
                         max_input_tokens=estimate_tokens(prompt) + 99,
                         max_output_tokens=512, timeout_ms=1000)
    assert backend.input_overhead == 100
    assert calls == []


def test_state_db_identity_usage_auxiliary_cost_and_isolation_are_reproduced(tmp_path):
    db = make_state_db(tmp_path / "state.db")
    reader = HermesStateDBEvidenceReader(db)
    evidence = reader.verify_execution(
        run_id=RUN_ID, session_id=RUN_ID, run_created_at=100.0, run_updated_at=101.0,
        runtime_provider="gemini", runtime_model=MODEL, events=run_events(),
    )
    assert evidence["identity_verified"] is True
    assert evidence["identity_verification_reason"] == "MATCHED_RUNS_RUNTIME_AND_STATE_DB"
    assert evidence["isolation_verified"] is True
    assert evidence["input_tokens_scope"] == "HERMES_SESSION"
    assert evidence["output_tokens_scope"] == "HERMES_SESSION"
    assert (evidence["input_tokens"], evidence["output_tokens"], evidence["total_tokens"]) == (500, 100, 600)
    assert evidence["main_api_call_count"] == 1
    assert evidence["auxiliary_api_call_count"] == 1
    assert evidence["auxiliary_usage"]["title_generation"]["api_call_count"] == 1
    assert evidence["auxiliary_input_tokens"] == 50
    assert evidence["auxiliary_output_tokens"] == 20
    assert evidence["total_cost_usd"] == pytest.approx(0.0006)
    assert evidence["total_cost_basis"] == "ESTIMATED"


def test_mixed_actual_and_estimated_cost_includes_auxiliary_calls(tmp_path):
    db = make_state_db(tmp_path / "mixed-cost.db")
    conn = sqlite3.connect(db)
    conn.execute("UPDATE session_model_usage SET actual_cost_usd=0.0004 WHERE task=''")
    conn.execute("UPDATE session_model_usage SET actual_cost_usd=0.0,estimated_cost_usd=0.0001 WHERE task='title_generation'")
    conn.commit()
    conn.close()
    evidence = HermesStateDBEvidenceReader(db).read_session_usage(
        run_id=RUN_ID, session_id=RUN_ID, run_created_at=100.0, run_updated_at=101.0,
    )
    assert evidence["actual_total_cost_usd"] == pytest.approx(0.0004)
    assert evidence["estimated_total_cost_usd"] == pytest.approx(0.0006)
    assert evidence["total_cost_usd"] == pytest.approx(0.0005)
    assert evidence["total_cost_basis"] == "MIXED"


def test_runtime_identity_empty_is_recovered_only_from_unique_state_db(tmp_path):
    db = make_state_db(tmp_path / "state.db")
    evidence = HermesStateDBEvidenceReader(db).read_session_usage(
        run_id=RUN_ID, session_id=RUN_ID, run_created_at=100.0, run_updated_at=101.0,
        runtime_provider=None, runtime_model=None,
    )
    assert evidence["identity_verified"] is True
    assert evidence["provider_executed"] == "gemini"
    assert evidence["model_executed"] == MODEL
    assert evidence["identity_verification_reason"] == "RECOVERED_FROM_UNIQUE_STATE_DB_USAGE"
    assert evidence["isolation_verified"] is False  # no Runs event replay was supplied


def test_provider_mapping_requires_provider_and_endpoint_pair():
    assert map_billing_provider("gemini", BASE_URL) == "gemini"
    assert map_billing_provider("gemini", "https://example.invalid/v1") is None
    assert map_billing_provider("openai", BASE_URL) is None


@pytest.mark.parametrize(("kwargs", "reason"), [
    ({"schema_version": 36}, "STATE_DB_SCHEMA_UNSUPPORTED"),
    ({"first_seen": 90.0}, "STATE_DB_TIME_WINDOW_MISMATCH"),
    ({"include_main": False}, "STATE_DB_MAIN_USAGE_MISSING"),
    ({"endpoint": "https://example.invalid/v1"}, "BILLING_PROVIDER_ENDPOINT_UNMAPPED"),
    ({"extra_messages": True}, "SESSION_REUSE_DETECTED"),
])
def test_state_db_ambiguous_or_invalid_evidence_is_rejected(tmp_path, kwargs, reason):
    db = make_state_db(tmp_path / "state.db", **kwargs)
    with pytest.raises(HermesStateEvidenceError) as caught:
        HermesStateDBEvidenceReader(db).read_session_usage(
            run_id=RUN_ID, session_id=RUN_ID, run_created_at=100.0, run_updated_at=101.0,
            runtime_provider=None, runtime_model=None,
        )
    assert caught.value.reason == reason


def test_session_reuse_error_preserves_message_and_usage_diagnostics(tmp_path):
    db = make_state_db(tmp_path / "state.db", extra_messages=True)
    with pytest.raises(HermesStateEvidenceError) as caught:
        HermesStateDBEvidenceReader(db).read_session_usage(
            run_id=RUN_ID, session_id=RUN_ID, run_created_at=100.0, run_updated_at=101.0,
        )
    assert caught.value.reason == "SESSION_REUSE_DETECTED"
    assert caught.value.metrics["user_message_count"] == 2
    assert caught.value.metrics["assistant_message_count"] == 2
    assert caught.value.metrics["total_tokens"] == 600


def test_runs_client_reply_uses_attested_identity_and_session_usage(tmp_path):
    db = make_state_db(tmp_path / "state.db")
    client = FakeRunsClient(runtime=False)
    request = make_advisory_request(b"offline prompt", provider="gemini", model=MODEL)
    reply = run_advisory_request(
        client, request, provider="gemini", model_requested=MODEL,
        timeout_ms=1000, state_db_path=db,
    )
    assert reply.identity_verified is True
    assert reply.identity_verification_reason == "RECOVERED_FROM_UNIQUE_STATE_DB_USAGE"
    assert reply.isolation_verified is True
    assert reply.provider_requested == reply.provider_executed == "gemini"
    assert reply.model_requested == reply.model_executed == MODEL
    assert reply.physical_session_id == RUN_ID
    assert reply.execution_provenance == "HERMES_RUNS_EVENTS_AND_STATE_DB_SCHEMA_35"
    assert reply.input_tokens_scope == reply.output_tokens_scope == "HERMES_SESSION"
    assert reply.total_tokens == 600
    assert reply.auxiliary_usage["title_generation"]["api_call_count"] == 1
    assert reply.estimated_total_cost_usd == pytest.approx(0.0006)
    assert reply.events_sha256 == sha256(b"fixture-events").hexdigest()


def test_runs_client_rejects_identity_mismatch_as_unattested(tmp_path):
    db = make_state_db(tmp_path / "state.db")
    client = FakeRunsClient(runtime=True, model="gemini-other-model")
    request = make_advisory_request(b"offline prompt", provider="gemini", model=MODEL)
    with pytest.raises(RunsError) as caught:
        run_advisory_request(client, request, provider="gemini", model_requested=MODEL,
                             timeout_ms=1000, state_db_path=db)
    assert caught.value.code == "PROVIDER_MODEL_UNATTESTED"
    assert caught.value.metrics["identity_verified"] is False
    assert caught.value.metrics["identity_verification_reason"] == "RUNTIME_STATE_IDENTITY_CONFLICT"


def test_runs_client_rejects_tool_approval_and_missing_event_isolation(tmp_path):
    tool_db = make_state_db(tmp_path / "tool.db", tool_count=1)
    tool_client = FakeRunsClient(events=run_events(intervening=("tool.started",)))
    request = make_advisory_request(b"offline prompt", provider="gemini", model=MODEL)
    with pytest.raises(RunsError) as tool_error:
        run_advisory_request(tool_client, request, provider="gemini", model_requested=MODEL,
                             timeout_ms=1000, state_db_path=tool_db)
    assert tool_error.value.code == "TOOL_CALLS_PRESENT"
    assert tool_error.value.metrics["identity_verified"] is True
    assert tool_error.value.metrics["isolation_verified"] is False

    approval_db = make_state_db(tmp_path / "approval.db")
    approval_client = FakeRunsClient(events=run_events(intervening=("approval.request",)))
    with pytest.raises(RunsError) as approval_error:
        run_advisory_request(approval_client, request, provider="gemini", model_requested=MODEL,
                             timeout_ms=1000, state_db_path=approval_db)
    assert approval_error.value.code == "APPROVAL_INTERVENED"

    missing_events_db = make_state_db(tmp_path / "events.db")
    missing_events_client = FakeRunsClient(events_error=True)
    with pytest.raises(RunsError) as events_error:
        run_advisory_request(missing_events_client, request, provider="gemini", model_requested=MODEL,
                             timeout_ms=1000, state_db_path=missing_events_db)
    assert events_error.value.code == "EXECUTION_ISOLATION_UNVERIFIED"
    assert events_error.value.metrics["identity_verified"] is True
    assert events_error.value.metrics["isolation_verified"] is False


def test_runs_client_rejects_reused_physical_session_with_provider_unattested(tmp_path):
    db = make_state_db(tmp_path / "reused.db", extra_messages=True)
    client = FakeRunsClient(runtime=False)
    request = make_advisory_request(b"offline prompt", provider="gemini", model=MODEL)
    with pytest.raises(RunsError) as caught:
        run_advisory_request(client, request, provider="gemini", model_requested=MODEL,
                             timeout_ms=1000, state_db_path=db)
    assert caught.value.code == "PROVIDER_MODEL_UNATTESTED"
    assert caught.value.metrics["identity_verified"] is False
    assert caught.value.metrics["identity_verification_reason"] == "SESSION_REUSE_DETECTED"


def test_publication_manifest_only_exposes_complete_ready_generation(tmp_path):
    path = tmp_path / "state" / "advisory_v3_publications.sqlite"
    store = PublicationManifestStore(path)
    expected = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "HYPEUSDT", "LINKUSDT")
    incomplete = store.publish(
        source_publication_sha256="a" * 64, source_scan_id=42,
        bar_cutoff_venue_ms=1_735_689_600_000, source_published_venue_ms=1_735_689_615_000,
        expected_symbols=expected, completed_symbols=expected[:-1],
        card_ids={symbol: sha256(symbol.encode()).hexdigest() for symbol in expected[:-1]},
    )
    assert incomplete["status"] == "INCOMPLETE"
    assert store.read_ready(incomplete["generation_id"]) is None
    ready = store.publish(
        source_publication_sha256="a" * 64, source_scan_id=42,
        bar_cutoff_venue_ms=1_735_689_600_000, source_published_venue_ms=1_735_689_615_000,
        expected_symbols=expected, completed_symbols=expected,
        card_ids={symbol: sha256(symbol.encode()).hexdigest() for symbol in expected},
    )
    assert ready["generation_id"] == incomplete["generation_id"]
    assert ready["status"] == "READY"
    assert store.read_ready(ready["generation_id"]) == ready
    next_generation = store.publish(
        source_publication_sha256="b" * 64, source_scan_id=43,
        bar_cutoff_venue_ms=1_735_704_000_000, source_published_venue_ms=1_735_704_015_000,
        expected_symbols=expected, completed_symbols=expected,
        card_ids={symbol: sha256(symbol.encode()).hexdigest() for symbol in expected},
    )
    assert next_generation["generation_id"] != ready["generation_id"]


def test_derived_title_without_auxiliary_usage_does_not_reject_main_run(tmp_path):
    db = make_state_db(tmp_path / "derived-title.db")
    conn = sqlite3.connect(db)
    conn.execute("UPDATE sessions SET title_source='derived'")
    conn.execute("DELETE FROM session_model_usage WHERE task='title_generation'")
    conn.commit()
    conn.close()
    request = make_advisory_request(b"offline prompt", provider="gemini", model=MODEL)
    reply = run_advisory_request(FakeRunsClient(), request, provider="gemini",
                                 model_requested=MODEL, timeout_ms=500, state_db_path=db)
    assert reply.identity_verified is True and reply.isolation_verified is True
    assert reply.auxiliary_accounting_status == "DERIVED_OR_UNAVAILABLE"
    assert reply.auxiliary_api_call_count == 0
    assert reply.total_tokens == 530
    assert reply.total_cost_usd == pytest.approx(0.0005)


def test_llm_title_usage_pending_is_bounded_and_does_not_reject_main_run(tmp_path):
    db = make_state_db(tmp_path / "pending-title.db")
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM session_model_usage WHERE task='title_generation'")
    conn.commit()
    conn.close()
    request = make_advisory_request(b"offline prompt", provider="gemini", model=MODEL)
    reply = run_advisory_request(FakeRunsClient(), request, provider="gemini",
                                 model_requested=MODEL, timeout_ms=1500, state_db_path=db)
    assert reply.identity_verified is True and reply.isolation_verified is True
    assert reply.auxiliary_accounting_status == "PENDING_AT_OBSERVATION"
    assert reply.auxiliary_api_call_count == 0
    assert reply.total_tokens == 530
    assert reply.total_cost_usd == pytest.approx(0.0005)


def test_late_title_usage_keeps_main_window_and_total_cost(tmp_path):
    db = make_state_db(tmp_path / "late-title.db")
    conn = sqlite3.connect(db)
    conn.execute("UPDATE session_model_usage SET last_seen=105.0 WHERE task='title_generation'")
    conn.commit()
    conn.close()
    metrics = HermesStateDBEvidenceReader(db).verify_execution(
        run_id=RUN_ID, session_id=RUN_ID, run_created_at=100.0,
        run_updated_at=101.0, events=run_events())
    assert metrics["auxiliary_accounting_status"] == "FINAL"
    assert metrics["total_tokens"] == 600
    assert metrics["total_cost_usd"] == pytest.approx(0.0006)


def test_run_event_sequence_gap_is_unattested(tmp_path):
    db = make_state_db(tmp_path / "gap.db")
    events = run_events()
    events[-1]["seq"] += 1
    with pytest.raises(HermesStateEvidenceError) as caught:
        HermesStateDBEvidenceReader(db).verify_execution(
            run_id=RUN_ID, session_id=RUN_ID, run_created_at=100.0,
            run_updated_at=101.0, events=events)
    assert caught.value.reason == "RUN_EVENTS_UNATTESTED"
    assert caught.value.metrics["isolation_verified"] is False
