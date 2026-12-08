"""Personal CLI consent, time budgets, trust configuration, and ledger archiving."""

from io import StringIO
from pathlib import Path
from types import SimpleNamespace
import json
import os
import sqlite3
import ssl
import stat

import pytest

from quant_core import cli
from quant_core.collector import ORIGIN_LOOPBACK
from quant_transport import scope, transport_v3
from quant_transport.budget import BudgetLedger, boot_id
from quant_transport.clock import SystemClock, TIMING_MODEL
from quant_transport.routes import HOST, TIME, Request, SourceBlocked

from loopback import serve_proxy, serve_venue
from support import fresh_dir, scope_document, write_scope
from test_runtime import pki


DEFAULT_BUDGET = {"max_requests": 39, "max_weight": 240, "rolling_60s": {"requests": 39, "weight": 600},
                  "headroom_weight": 20}


def operator_state(monkeypatch, tmp_path):
    state = fresh_dir(tmp_path, "state")
    state_path = cli.state_path
    monkeypatch.setattr(cli, "state_path", lambda path=None: state if path is None else state_path(path))
    return state


@pytest.mark.parametrize("proxy_mode", [False, True])
def test_config_is_created_once_with_private_mode_and_documented_defaults(tmp_path, monkeypatch, proxy_mode):
    if proxy_mode:
        monkeypatch.setenv("HTTPS_PROXY", scope.DEFAULT_PROXY)
    state = fresh_dir(tmp_path, "state")
    path = state / "config.json"
    data, original = scope.load_personal_config(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert data["transport_profile"] == {"mode": "EXPLICIT_LOCAL_PROXY" if proxy_mode else "DIRECT",
                                         "proxy_uri": scope.DEFAULT_PROXY if proxy_mode else None}
    assert data["funding_weight_policy"]["provenance"] == "OWNER_EMPIRICAL_CONSERVATIVE_CAP"
    assert data["funding_weight_policy"]["assumed_debit_d"] == 5
    assert data["budget"] == DEFAULT_BUDGET
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    assert scope.load_personal_config(path)[1] == original == path.read_bytes()


def test_system_ca_context_retains_verified_tls_settings():
    context = transport_v3.pinned_context(None, scope.SYSTEM_CA)
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    assert not context.hostname_checks_common_name
    assert context.cert_store_stats()["x509_ca"] > 0


def test_handshake_uses_remaining_connect_deadline_not_body_idle(monkeypatch, tmp_path):
    assert (TIMING_MODEL.connect_ms, TIMING_MODEL.idle_ms, TIMING_MODEL.request_timeout_ms,
            TIMING_MODEL.exchange_info_timeout_ms, TIMING_MODEL.scan_timeout_ms,
            TIMING_MODEL.max_clock_uncertainty_ms, TIMING_MODEL.max_wall_step_ms,
            TIMING_MODEL.fast_freshness_ms, TIMING_MODEL.retry) == (5000, 4000, 8000, 12000, 120000, 2500, 1000, 10000, 0)
    state = fresh_dir(tmp_path, "state")
    now = SystemClock().sample().wall_ms
    live_scope = scope.personal_scope(state / "config.json", "S2_CANARY", now)
    transport = transport_v3.TransportV3(scope.confirm_personal(live_scope, yes=True))
    ledger = BudgetLedger(state / "market_evidence.sqlite")
    scan = ledger.claim(live_scope, ORIGIN_LOOPBACK)
    spend = ledger.reserve(scan, live_scope, Request(TIME, {}))
    timeouts = []

    class Connection:
        def close(self):
            pass

        def settimeout(self, timeout):
            timeouts.append(timeout)

    conn = Connection()
    monkeypatch.setattr(transport_v3, "time", SimpleNamespace(monotonic=lambda: 100.0))
    monkeypatch.setattr(transport_v3, "remaining", lambda deadline: deadline - 100.0)
    monkeypatch.setattr(transport_v3, "resolve_direct", lambda deadline: "1.1.1.1")
    monkeypatch.setattr(transport_v3, "socket_to", lambda *args: conn)
    wrapped = []

    def handshake(socket, *, server_hostname):
        wrapped.append((socket, server_hostname))
        return SimpleNamespace(version=lambda: "TLSv1.3", selected_alpn_protocol=lambda: "http/1.1",
                               getpeercert=lambda *, binary_form: b"verified leaf", close=lambda: None)

    monkeypatch.setattr(transport, "context", SimpleNamespace(wrap_socket=handshake))
    expected = transport_v3.Reply(200, {}, b"{}")
    monkeypatch.setattr(transport, "_request", lambda *args: expected)
    with transport:
        assert transport.send(spend, 115.0) is expected
    assert timeouts == [5.0] and wrapped == [(conn, HOST)]


@pytest.mark.parametrize("answer,authorized", [("y\n", True), ("\n", False)])
def test_personal_confirmation_accepts_yes_only(tmp_path, capsys, monkeypatch, answer, authorized):
    state = fresh_dir(tmp_path, "state")
    config_scope = scope.personal_scope(state / "config.json", "S2_CANARY", SystemClock().sample().wall_ms)
    confirmed_foreground = []
    monkeypatch.setattr(scope, "require_foreground", lambda: confirmed_foreground.append(True))
    monkeypatch.setattr(scope.sys, "stdin", StringIO(answer))
    if authorized:
        assert scope.confirm_personal(config_scope, yes=False).scope == config_scope
    else:
        with pytest.raises(SourceBlocked, match="CONFIRMATION_DECLINED"):
            scope.confirm_personal(config_scope, yes=False)
    assert confirmed_foreground == [True]
    assert "Proceed? [y/N]: " in capsys.readouterr().out


@pytest.mark.parametrize("stage,count,cards", [("S2_CANARY", 2, 0), ("S3_PLAN_A", 39, 3)])
def test_personal_yes_uses_system_ca_and_generated_run_id_on_loopback(stage, count, cards, tmp_path, pki, monkeypatch, capsys):
    state = operator_state(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "ORIGIN_GENUINE", ORIGIN_LOOPBACK)
    ca, leaves = pki
    from_system = ssl.create_default_context

    def fixture_default():
        context = from_system()
        context.load_verify_locations(cafile=str(ca))
        return context

    monkeypatch.setattr(transport_v3.ssl, "create_default_context", fixture_default)
    with serve_venue(leaves["good"]) as venue, serve_proxy(venue.server_address[1]) as proxy:
        config = scope.default_personal_config()
        config["transport_profile"] = {"mode": "EXPLICIT_LOCAL_PROXY",
                                       "proxy_uri": f"http://127.0.0.1:{proxy.server_address[1]}"}
        path = write_scope(state / "config.json", config)
        original = path.read_bytes()
        assert cli.main(["scan", "--live", "--stage", stage, "--yes"]) == 0
        scan = json.loads(capsys.readouterr().out)
        assert scan["attempts"] == count and scan["cards"] == cards and scan["retry"] == 0
        assert scan["run_id"].startswith(stage.lower() + "-")
        assert scan["lane"] == "SYNTHETIC_QA_ONLY"
        assert len(proxy.records) == len(venue.records) == count
        assert venue.snis == [HOST] * count
        assert path.read_bytes() == original
    with sqlite3.connect(state / "market_evidence.sqlite") as db:
        binding, = db.execute("SELECT scope FROM runs WHERE run_id=?", (scan["run_id"],)).fetchone()
        binding = json.loads(binding)
        assert binding["ca_bundle_sha256"] == scope.SYSTEM_CA
        caps = binding["budget"]
        assert (caps["max_requests"], caps["max_weight"]) == ((2, 2) if stage == "S2_CANARY" else (39, 240))
        assert caps["rolling_requests"] == 39 and caps["headroom_weight"] == 20
        assert {json.loads(row[0])["tls"]["ca_bundle_sha256"] for row in db.execute("SELECT response FROM debits")} == {
            scope.SYSTEM_CA,
        }
    again = scope.personal_scope(path, stage, SystemClock().sample().wall_ms)
    assert again.run_id != scan["run_id"]
    if cards:
        assert cli.main(["replay", "--state", str(state)]) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "REPLAY_MATCH"


@pytest.mark.parametrize("env", ["SSLKEYLOGFILE", "QUANT_LIVE", "B5_ENABLED", "QUANT_YES"])
def test_yes_cannot_override_rejected_environment(env, tmp_path, monkeypatch, capsys):
    state = operator_state(monkeypatch, tmp_path)
    monkeypatch.setenv(env, "1")
    assert cli.main(["scan", "--live", "--stage", "S2_CANARY", "--yes"]) == 2
    error = json.loads(capsys.readouterr().err)["error"]
    assert error == ("TLS_KEY_LOG_FORBIDDEN" if env == "SSLKEYLOGFILE" else "LIVE_ENVIRONMENT_SWITCH_FORBIDDEN")
    assert list(state.iterdir()) == []


def test_yes_cannot_override_conflicting_ambient_proxy(tmp_path, monkeypatch, capsys):
    state = operator_state(monkeypatch, tmp_path)
    config = scope.default_personal_config()
    assert config["transport_profile"] == {"mode": "DIRECT", "proxy_uri": None}
    write_scope(state / "config.json", config)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7897")
    assert cli.main(["scan", "--live", "--stage", "S2_CANARY", "--yes"]) == 2
    assert json.loads(capsys.readouterr().err)["error"] == "AMBIENT_PROXY_CONFLICT"
    assert not (state / "market_evidence.sqlite").exists()


def test_stage_without_yes_requires_foreground_terminal(tmp_path, monkeypatch, capsys):
    state = operator_state(monkeypatch, tmp_path)
    assert cli.main(["scan", "--live", "--stage", "S2_CANARY"]) == 2
    assert json.loads(capsys.readouterr().err)["error"] == "FOREGROUND_TTY_REQUIRED"
    assert list(state.iterdir()) == []


def test_reset_stop_archives_evidence_byte_for_byte(tmp_path, monkeypatch, capsys):
    state = operator_state(monkeypatch, tmp_path)
    ledger = BudgetLedger(state / "market_evidence.sqlite")
    with ledger.connection(write=True) as db:
        ledger._set(db, "permanent_stop", 451)
    before = ledger.path.read_bytes()
    assert cli.main(["reset-stop"]) == 0
    out = json.loads(capsys.readouterr().out)
    archive = Path(out["archive"])
    assert out["status"] == "EVIDENCE_ARCHIVED"
    assert archive.parent == state and archive.name.startswith("archived-evidence-")
    assert not ledger.path.exists() and archive.read_bytes() == before
    assert cli.main(["reset-stop"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "NO_EVIDENCE_TO_ARCHIVE"


@pytest.mark.parametrize("stop", [403, 418, 429])
def test_reset_stop_preserves_venue_ban_and_cooldown(stop, tmp_path, monkeypatch, capsys):
    state = operator_state(monkeypatch, tmp_path)
    ledger = BudgetLedger(state / "market_evidence.sqlite")
    with ledger.connection(write=True) as db:
        if stop == 429:
            now = SystemClock().sample()
            ledger._set(db, "cooldown", [now.wall_ms + 60_000, boot_id(), now.mono_ms + 60_000, now.wall_ms])
        else:
            ledger._set(db, "permanent_stop", stop)
    assert cli.main(["reset-stop"]) == 2
    assert json.loads(capsys.readouterr().err)["error"] == ("VENUE_COOLDOWN" if stop == 429 else "STICKY_VENUE_STOP")
    assert ledger.path.exists() and not list(state.glob("archived-evidence-*.sqlite"))



def test_archiving_preserves_active_request_window(tmp_path, monkeypatch):
    from quant_transport.clock import Sample

    state = operator_state(monkeypatch, tmp_path)
    stamp = SystemClock().sample()
    live_scope = scope.personal_scope(state / "config.json", "S2_CANARY", stamp.wall_ms)
    ledger = BudgetLedger(state / "market_evidence.sqlite")
    scan = ledger.claim(live_scope, ORIGIN_LOOPBACK)
    ledger.reserve(scan, live_scope, Request(TIME, {}))
    assert cli.reset_stop(state)["status"] == "EVIDENCE_ARCHIVED"
    with pytest.raises(SourceBlocked, match="ARCHIVED_RATE_WINDOW_ACTIVE"):
        cli.require_archived_budget_expired(state)
    later = Sample(stamp.wall_ms + 61_000, stamp.mono_ms + 61_000)
    monkeypatch.setattr(cli, "SystemClock", lambda: SimpleNamespace(sample=lambda: later))
    cli.require_archived_budget_expired(state)


def test_v611_callback_config_is_admitted_without_changing_transport_scope(tmp_path, monkeypatch):
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    state = fresh_dir(tmp_path, "state")
    path = state / "config.json"
    data, _ = scope.load_personal_config(path)
    now = SystemClock().sample().wall_ms
    before = scope.personal_scope(path, "S3_PLAN_A", now)
    data["client05_callback"] = {
        "enabled": True, "enable_v6_terminal": True,
        "pairing_policy": "/example/paired-owner.json", "audience_open_id": "ou_fixture",
    }
    raw = json.dumps(data).encode()
    path.write_bytes(raw)
    loaded, actual = scope.load_personal_config(path)
    assert loaded == data and actual == raw
    after = scope.personal_scope(path, "S3_PLAN_A", now)
    assert after.transport_profile == before.transport_profile
    assert after.symbols == before.symbols and after.budget == before.budget
    data["trade_enabled"] = True
    path.write_text(json.dumps(data))
    with pytest.raises(SourceBlocked, match="INVALID_PERSONAL_CONFIG"):
        scope.load_personal_config(path)
