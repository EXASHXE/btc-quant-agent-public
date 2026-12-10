from __future__ import annotations

import json
from hashlib import sha256
from time import monotonic

import pytest
from test_w2_g2_native_runtime_5sym import load_infra

from quant_agent_bridge import hermes_runs_client


@pytest.mark.parametrize("optional", [
    {"max_hermes_session_tokens": 32_768},
    {"max_hermes_session_input_tokens": 16_384},
    {"max_hermes_session_tokens": 32_768, "max_hermes_session_input_tokens": 16_384},
])
def test_ingress_accepts_each_optional_session_cap_configuration(monkeypatch, optional):
    ingress = load_infra(monkeypatch, "run_feishu_ingress")
    config = {
        "provider": "gemini",
        "fast_model": "gemini-4-hydrogen",
        "deep_model": "gemini-4-hydrogen",
        **optional,
    }
    assert ingress._validate_client05_advisory_config(config) is config


def test_ingress_rejects_unknown_advisory_config_key(monkeypatch):
    ingress = load_infra(monkeypatch, "run_feishu_ingress")
    with pytest.raises(ValueError, match="FEISHU_GATEWAY_CONFIG"):
        ingress._validate_client05_advisory_config({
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
