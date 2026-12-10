from __future__ import annotations

import json
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from time import monotonic

import pytest

RELAY = Path(__file__).resolve().parents[2] / "infrastructure/feishu-relay"

from quant_agent_bridge import hermes_runs_client


@pytest.mark.parametrize("optional", [
    {"max_hermes_session_tokens": 32_768},
    {"max_hermes_session_input_tokens": 16_384},
    {"max_hermes_session_tokens": 32_768, "max_hermes_session_input_tokens": 16_384},
])
def test_ingress_accepts_each_optional_session_cap_configuration(monkeypatch, optional):
    monkeypatch.syspath_prepend(str(RELAY))
    from run_feishu_production_gateway import _validate_advisory_config
    config = {
        "enabled": True,
        "v3": {},
        "provider": "gemini",
        "fast_model": "gemini-4-hydrogen",
        "deep_model": "gemini-4-hydrogen",
        **optional,
    }
    _validate_advisory_config(config)


def test_ingress_rejects_unknown_advisory_config_key(monkeypatch):
    monkeypatch.syspath_prepend(str(RELAY))
    from run_feishu_production_gateway import _validate_advisory_config
    with pytest.raises(ValueError, match="FEISHU_PRODUCTION_ADVISORY_CONFIG"):
        _validate_advisory_config({
            "enabled": True,
        "v3": {},
            "provider": "gemini",
            "fast_model": "gemini-4-hydrogen",
            "deep_model": "gemini-4-hydrogen",
            "unexpected": True,
        })


def test_events_stream_has_independent_cap_and_accepts_over_64k(monkeypatch, tmp_path):
    run_id = "run_" + "a" * 32
    payload = json.dumps({
        "event": "run.created",
        "run_id": run_id,
        "seq": 0,
        "padding": "x" * 70_000,
    }, separators=(",", ":")).encode()
    raw = b"data: " + payload + b"\n\n"
    assert hermes_runs_client.MAX_WIRE_BYTES < len(raw) < hermes_runs_client.MAX_EVENTS_WIRE_BYTES
    observed = {}

    class FakeSocket:
        def shutdown(self, *_):
            return None

    class FakeResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def getheader(self, name):
            return "text/event-stream" if name == "Content-Type" else None

        def read(self, maximum):
            observed["read_limit"] = maximum
            return raw[:maximum]

    class FakeConnection:
        def __init__(self, host, port, timeout):
            observed.update(host=host, port=port, timeout=timeout)
            self.sock = FakeSocket()

        def connect(self):
            return None

        def request(self, method, path, *, headers):
            observed.update(method=method, path=path, headers=headers)

        def getresponse(self):
            return FakeResponse()

        def close(self):
            return None

    monkeypatch.setattr(hermes_runs_client, "private_credential", lambda _directory: "fixture-token")
    monkeypatch.setattr(hermes_runs_client.http.client, "HTTPConnection", FakeConnection)
    client = hermes_runs_client.HermesRunsClient(tmp_path, port=8642)
    events, digest = client.events(run_id, deadline=monotonic() + 3.0)

    assert observed["read_limit"] == hermes_runs_client.MAX_EVENTS_WIRE_BYTES + 1
    assert observed["method"] == "GET"
    assert observed["path"] == f"/v1/runs/{run_id}/events"
    assert len(events) == 1 and events[0]["padding"] == "x" * 70_000
    assert digest == sha256(raw).hexdigest()


def test_runs_completion_time_uses_terminal_sse_timestamp_when_poll_omits_updated_at():
    from quant_agent_bridge.hermes_runs_client import _run_completion_timestamp

    run_id = "run_" + "a" * 32
    status = {"run_id": run_id, "status": "completed", "created_at": Decimal("100.0")}
    events = [
        {"event": "message.delta", "run_id": run_id, "seq": 0, "timestamp": 100.5},
        {"event": "run.completed", "run_id": run_id, "seq": 1, "timestamp": Decimal("101.25")},
    ]
    assert _run_completion_timestamp(status, events, run_id) == 101.25


def test_runs_completion_time_prefers_valid_poll_updated_at():
    from quant_agent_bridge.hermes_runs_client import _run_completion_timestamp

    run_id = "run_" + "a" * 32
    status = {"run_id": run_id, "status": "completed", "updated_at": 102.5}
    events = [{"event": "run.completed", "run_id": run_id, "seq": 0, "timestamp": 101.25}]
    assert _run_completion_timestamp(status, events, run_id) == 102.5


@pytest.mark.parametrize("events", [
    [],
    [{"event": "message.delta", "run_id": "run_" + "a" * 32, "seq": 0, "timestamp": 101.0}],
    [{"event": "run.completed", "run_id": "run_" + "b" * 32, "seq": 0, "timestamp": 101.0}],
    [{"event": "run.completed", "run_id": "run_" + "a" * 32, "seq": 0}],
])
def test_runs_completion_time_fails_closed_without_matching_terminal_timestamp(events):
    from quant_agent_bridge.hermes_runs_client import _run_completion_timestamp

    run_id = "run_" + "a" * 32
    status = {"run_id": run_id, "status": "completed", "created_at": 100.0}
    assert _run_completion_timestamp(status, events, run_id) is None


def test_runs_status_timestamps_normalize_decimal_json_numbers():
    from quant_agent_bridge.hermes_runs_client import _run_timestamp

    assert _run_timestamp(Decimal("100.25")) == 100.25
    assert _run_timestamp(100) == 100.0
    assert _run_timestamp("100.25") is None
    assert _run_timestamp(float("inf")) is None


@pytest.mark.parametrize("text", [
    "暂无可执行信号",
    "当前不具备可执行条件",
    "目前不可执行",
    "尚未达到EXECUTABLE状态",
    "not yet executable",
    "non-executable setup",
])
def test_v3_status_promotion_filter_allows_explicit_negative_context(text):
    from quant_agent_bridge.advisory_v3 import _positive_status_promotion

    assert _positive_status_promotion(text) is False


@pytest.mark.parametrize("text", [
    "已出现可执行信号",
    "当前状态为EXECUTABLE",
    "This setup is executable",
])
def test_v3_status_promotion_filter_rejects_affirmative_promotion(text):
    from quant_agent_bridge.advisory_v3 import _positive_status_promotion

    assert _positive_status_promotion(text) is True


def test_v3_allows_only_cited_evidence_backed_project_codes_in_visible_text():
    from quant_agent_bridge.advisory_v3 import _strip_cited_evidence_codes

    evidence = {
        "knowledge.B2": ["KNOWLEDGE", "Frozen B2 is a deterministic baseline."],
        "knowledge.G-H5": ["KNOWLEDGE", "GH5 is the current integration package."],
    }
    text = "B2 remains the baseline; G-H5 is the integration package."
    stripped = _strip_cited_evidence_codes(
        text, ["knowledge.B2", "knowledge.G-H5"], evidence
    )
    assert stripped == " remains the baseline;  is the integration package."
    assert _strip_cited_evidence_codes(text, ["knowledge.RISK"], evidence) == text
