"""Offline vertical verification for the event advisory consumer."""

import ast
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import stat
from threading import Event
from types import SimpleNamespace

import pytest

from quant_agent_bridge.candidate_events import classify_candidate_events
from quant_agent_bridge.event_advisory import (
    BackendReply, EVENT_ADVISORY_V1_JSON_SCHEMA, FIXTURE_MODEL, FixtureAdvisoryBackend,
    validate_event_advisory_v1,
)
from quant_agent_bridge.event_llm_gate import EventAdvisoryGate, EventAdvisoryPolicy
from quant_agent_bridge.feishu_card import render_card, render_event_cards
from quant_core import cli
from quant_core.collector import GENUINE
from quant_core.event_bus import EventBus, EventBusPolicy
from quant_core.journal import Journal
from quant_core.model import DEFAULT_POLICY, digest
from quant_core.monitoring_contracts import ACCOUNT_SCHEMA, AccountContextV1, utc_timestamp
from quant_core.radar_runtime import radar_state_path

from test_i1_monitoring import MS, TICK, genuine_card, radar_response
from test_s5_radar_runtime import field_fixture
from test_s6_bridge import make_envelope, write_sidecar
from test_s6_dependencies import FROZEN_B2_KERNEL_SHA256, FROZEN_CLOCK_SHA256

NOW = TICK + 35_000
DAY = 86_400_000
REPO = Path(__file__).resolve().parents[2]
BUS_POLICY = EventBusPolicy(enabled=True, cooldown_seconds=0)
GATE_POLICY = EventAdvisoryPolicy(enabled=True)


def candidate(tick=TICK, *, symbol="BTCUSDT", status="WATCH"):
    card = genuine_card(tick, symbol=symbol, status=status)
    context = radar_response(card, tick)
    previous = None
    if status in ("NO_SETUP", "INVALID"):
        old = genuine_card(tick - MS, symbol=symbol)
        previous = (old, radar_response(old, tick - MS, regime="1D_DOWN|4H_RANGE"))
    event, = classify_candidate_events(card, context, tick_ms=tick, previous=previous)
    return event, card, context


@pytest.fixture
def bus(private_state):
    return EventBus(private_state / "events.sqlite", BUS_POLICY)


class Recorder(FixtureAdvisoryBackend):
    def __init__(self, edit=None, *, executed=FIXTURE_MODEL):
        self.calls = []
        self.edit = edit
        self.executed = executed

    def generate(self, prompt, **limits):
        self.calls.append((json.loads(prompt), limits))
        reply = super().generate(prompt, **limits)
        output = self.edit(json.loads(reply.output)) if self.edit else reply.output
        if type(output) is not bytes:
            output = json.dumps(output, separators=(",", ":")).encode()
        return BackendReply(output, self.executed)


def process(bus, data, *, now=NOW, policy=GATE_POLICY, backend=None, account=None):
    event, card, context = data
    assert bus.publish([event], now_ms=now) == {event.event_id: "ENQUEUED"}
    worker = EventAdvisoryGate(bus, policy, backend or Recorder(), account_provider=account)
    return worker.run_one(clock_ms=lambda: now, load_card=lambda _event: (card, context))


def test_lease_reclaim_and_fenced_dispatch(bus):
    event, _, _ = candidate()
    bus.publish([event], now_ms=NOW)

    def claim():
        return EventBus(bus.path, BUS_POLICY).claim(now_ms=NOW, lease_ms=100)

    with ThreadPoolExecutor(max_workers=2) as pool:
        leases = [lease for lease in pool.map(lambda _: claim(), range(2)) if lease is not None]
    first, = leases
    assert not bus.acknowledge(event.event_id, "DISPATCHED", now_ms=NOW)
    assert bus.pending(now_ms=NOW) == ()
    recovered = EventBus(bus.path, BUS_POLICY)
    second = recovered.claim(now_ms=NOW + 100, lease_ms=500)
    assert second.event == first.event and second.token != first.token
    assert not bus.finish_claim(first, "REJECTED", "STALE_OWNER", now_ms=NOW + 100)
    with pytest.raises(ValueError, match="UNRESERVED_DISPATCH"):
        bus.finish_claim(second, "DISPATCHED", "DRY_RUN_VERIFIED", now_ms=NOW + 100, advisory={})
    assert bus.reserve_invocation(second, now_ms=NOW + 100, daily_cap=3, cooldown_seconds=0) == "RESERVED"
    assert bus.reserve_invocation(second, now_ms=NOW + 100, daily_cap=3, cooldown_seconds=0) == "ALREADY_RESERVED"
    assert bus.finish_claim(second, "REJECTED", "BACKEND_ERROR", now_ms=NOW + 101)
    assert recovered.outcome(event.event_id, now_ms=NOW + 102) == {
        "status": "REJECTED", "reason": "BACKEND_ERROR", "advisory": None,
        "advisory_status": "NOT_GENERATED", "delivery_status": "NOT_SENT",
    }
    assert recovered.claim(now_ms=NOW + 102, lease_ms=100) is None


def test_process_crash_after_charge_expires_without_retry(bus):
    event, _, _ = candidate()
    bus.publish([event], now_ms=NOW)
    pid = os.fork()
    if pid == 0:
        child = EventBus(bus.path, BUS_POLICY)
        claim = child.claim(now_ms=NOW, lease_ms=300)
        assert child.reserve_invocation(claim, now_ms=NOW, daily_cap=1, cooldown_seconds=0) == "RESERVED"
        os._exit(41)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 41
    restarted = EventBus(bus.path, BUS_POLICY)
    assert restarted.claim(now_ms=NOW + 299, lease_ms=300) is None
    assert restarted.claim(now_ms=NOW + 300, lease_ms=300) is None
    assert restarted.outcome(event.event_id, now_ms=NOW + 300) == {
        "status": "EXPIRED", "reason": "INVOCATION_UNCERTAIN", "advisory": None,
        "advisory_status": "NOT_GENERATED", "delivery_status": "NOT_SENT",
    }
    assert restarted.publish([event], now_ms=NOW + 300) == {event.event_id: "DUPLICATE"}
    newer, _, _ = candidate(symbol="ETHUSDT")
    restarted.publish([newer], now_ms=NOW + 300)
    lease = restarted.claim(now_ms=NOW + 300, lease_ms=100)
    assert restarted.reserve_invocation(lease, now_ms=NOW + 300, daily_cap=1,
                                        cooldown_seconds=0) == "DAILY_CAP"


def test_i1_database_migrates_in_place_and_preserves_pending(bus):
    event, _, _ = candidate()
    bus.publish([event], now_ms=NOW)
    with sqlite3.connect(bus.path) as db:
        db.execute("DROP TABLE event_claims")
        db.execute("DROP TABLE event_invocations")
        db.execute("DROP TABLE guardian_deliveries")
        db.execute("PRAGMA user_version=1")
    reopened = EventBus(bus.path, BUS_POLICY)
    assert reopened.claim(now_ms=NOW, lease_ms=100).event == event
    with sqlite3.connect(bus.path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (3,)


def test_bus_ttl_expires_lease_before_any_invocation(private_state):
    bus = EventBus(private_state / "ttl.sqlite", EventBusPolicy(enabled=True, ttl_seconds=36))
    event, _, _ = candidate()
    bus.publish([event], now_ms=NOW)
    lease = bus.claim(now_ms=NOW, lease_ms=5000)
    assert lease.deadline_ms == TICK + 36_000
    due = TICK + 36_000
    assert bus.reserve_invocation(lease, now_ms=due, daily_cap=3, cooldown_seconds=0) == "LEASE_LOST"
    assert bus.outcome(event.event_id, now_ms=due)["reason"] == "EVENT_EXPIRED"


def test_strict_private_db_and_sqlite_journal_modes(bus):
    assert stat.S_IMODE(bus.path.stat().st_mode) == 0o600
    event, _, _ = candidate()
    bus.publish([event], now_ms=NOW)
    journal = bus.path.with_name(bus.path.name + "-journal")
    with bus._transaction() as db:
        db.execute("UPDATE candidate_events SET status='REJECTED'")
        assert stat.S_IMODE(journal.stat().st_mode) == 0o600
    assert not journal.exists()
    journal.touch(mode=0o644)
    with pytest.raises(ValueError, match="EVENT_BUS_FILE_PERMISSIONS"):
        EventBus(bus.path, BUS_POLICY)
    journal.unlink()
    wal = bus.path.with_name(bus.path.name + "-wal")
    wal.touch(mode=0o600)
    with pytest.raises(ValueError, match="EVENT_BUS_FILE_PERMISSIONS"):
        bus.pending(now_ms=NOW)
    wal.unlink()
    bus.path.chmod(0o644)
    with pytest.raises(ValueError, match="EVENT_BUS_FILE_PERMISSIONS"):
        bus.pending(now_ms=NOW)


def test_default_off_does_not_claim_charge_or_load_sources(bus):
    event, _, _ = candidate()
    backend = Recorder()
    result = process(bus, candidate(), policy=EventAdvisoryPolicy(), backend=backend)
    assert result is None and backend.calls == []
    assert bus.pending(now_ms=NOW) == (event,)
    assert bus.outcome(event.event_id, now_ms=NOW)["reason"] is None


def test_per_symbol_cooldown_and_daily_cap_survive_restart(bus):
    calls = Recorder()
    limits = replace(GATE_POLICY, daily_call_cap=1)
    assert process(bus, candidate(), policy=limits, backend=calls)["status"] == "READY_FOR_DELIVERY"
    bus = EventBus(bus.path, BUS_POLICY)
    assert process(bus, candidate(TICK + MS), now=NOW + MS, backend=calls)["reason"] == "SYMBOL_COOLDOWN"
    assert process(bus, candidate(TICK + MS, symbol="ETHUSDT"), now=NOW + MS,
                   policy=limits, backend=calls)["reason"] == "DAILY_CAP"
    assert process(bus, candidate(TICK + DAY), now=NOW + DAY,
                   policy=limits, backend=calls)["status"] == "READY_FOR_DELIVERY"
    assert len(calls.calls) == 2


@pytest.mark.parametrize(("status", "age", "policy_changes", "reason"), [
    ("WATCH", 301_000, {}, "EVENT_STALE"),
    ("INVALID", 35_000, {}, "EVENT_SEVERITY_OR_CLOCK"),
    ("WATCH", 35_000, {"max_input_tokens": 128}, "INPUT_BUDGET"),
])
def test_pre_gate_rejects_stale_low_severity_and_oversized_input(bus, status, age, policy_changes, reason):
    backend = Recorder()
    outcome = process(bus, candidate(status=status), now=TICK + age,
                      policy=replace(GATE_POLICY, **policy_changes), backend=backend)
    assert outcome["reason"] == reason and backend.calls == []
    assert outcome["status"] == ("EXPIRED" if reason == "EVENT_STALE" else "REJECTED")


@pytest.mark.parametrize("status", ["UNAVAILABLE_LOCKED", "FRESH", "STALE"])
def test_account_snapshot_contract_and_grounded_advisory(bus, status):
    backend = Recorder(executed=None if status == "STALE" else FIXTURE_MODEL)
    account = None
    if status != "UNAVAILABLE_LOCKED":
        stamp = utc_timestamp(NOW - (1000 if status == "FRESH" else 4_000_000))
        snapshot = AccountContextV1(ACCOUNT_SCHEMA, status, stamp, "42", "0", "1", "5", "8")
        account = SimpleNamespace(read=lambda: snapshot)
    event, card, context = candidate()
    result = process(bus, (event, card, context), backend=backend, account=account)
    assert result["status"] == "READY_FOR_DELIVERY" and result["reason"] == "DRY_RUN_VERIFIED"
    assert (result["advisory_status"], result["delivery_status"]) == ("VERIFIED", "READY_FOR_DELIVERY")
    advisory = validate_event_advisory_v1(result["advisory"])
    assert set(result["advisory"]) == set(EVENT_ADVISORY_V1_JSON_SCHEMA["required"])
    assert advisory.account_context_status == status and advisory.core_market_status == "WATCH"
    assert advisory.model_executed == ("UNKNOWN" if status == "STALE" else FIXTURE_MODEL)
    with pytest.raises(FrozenInstanceError):
        advisory.grounded_summary = "wrong"
    facts, limits = backend.calls[0]
    assert facts["account"]["status"] == status
    assert ("gross_exposure_usdt" in facts["account"]) is (status == "FRESH")
    assert "Never infer balances or positions" in facts["instruction"]
    assert limits["max_input_tokens"] == GATE_POLICY.max_input_tokens
    assert limits["max_output_tokens"] == GATE_POLICY.max_output_tokens
    assert result["card_a"] == render_card(card, market_context=context)
    assert result["card_b"] == render_event_cards(card, context, event, advisory=advisory)["card_b"]
    assert result["card_b"]["header"]["title"]["content"].endswith("Card B · Advisory")
    assert 'INTENDED_ACTION' not in json.dumps(result["card_b"])
    reopened = EventBus(bus.path, BUS_POLICY)
    assert reopened.outcome(event.event_id, now_ms=NOW) == {
        "status": "READY_FOR_DELIVERY", "reason": "DRY_RUN_VERIFIED", "advisory": result["advisory"],
        "advisory_status": "VERIFIED", "delivery_status": "READY_FOR_DELIVERY",
    }
    assert reopened.claim(now_ms=NOW, lease_ms=100) is None
    assert reopened.publish([event], now_ms=NOW) == {event.event_id: "DUPLICATE"}


@pytest.mark.parametrize(("status", "edit"), [
    ("WATCH", lambda out: out | {"summary_code": "EXECUTABLE"}),
    ("NO_SETUP", lambda out: out | {"summary_code": "EXECUTABLE"}),
    ("WATCH", lambda out: out | {"entry_low": "100000", "status": "WATCH"}),
    ("WATCH", lambda out: out | {"risk_codes": ["Mark price is 14.7"]}),
    ("WATCH", lambda out: out | {"balances": {"USDT": "500"}}),
    ("WATCH", lambda out: out | {"risk_codes": ["ACCOUNT_SNAPSHOT_ONLY"]}),
    ("WATCH", lambda out: out | {"invalidation_codes": ["Place a market buy order"]}),
    ("WATCH", lambda out: out | {"risk_codes": ["ACCOUNT_LOCKED", "uid=1735689"]}),
    ("WATCH", lambda out: out | {"event_id": "0" * 64}),
    ("WATCH", lambda out: b'{"event_id":"first","event_id":"second"}'),
    ("WATCH", lambda out: b"x" * 513),
    ("WATCH", lambda out: []),
])
def test_verifier_rejects_untrusted_output_and_renders_card_a_only(bus, status, edit):
    data = candidate(status=status)
    result = process(bus, data, backend=Recorder(edit))
    assert result["status"] == "REJECTED" and result["reason"] == "VERIFIER_REJECTED"
    assert result["advisory"]["verification_status"] == "REJECTED_FALLBACK"
    assert (result["advisory_status"], result["delivery_status"]) == ("REJECTED_FALLBACK", "NOT_SENT")
    assert result["advisory"]["core_market_status"] == status
    assert result["card_a"] == render_card(data[1], market_context=data[2])
    assert result["card_b"] is None
    assert bus.outcome(data[0].event_id, now_ms=NOW) == {
        "status": "REJECTED", "reason": "VERIFIER_REJECTED", "advisory": result["advisory"],
        "advisory_status": "REJECTED_FALLBACK", "delivery_status": "NOT_SENT",
    }


def test_rejects_secret_metadata_and_raw_errors(bus):
    data = candidate()
    rejected = process(bus, data, backend=Recorder(executed="sk-secret-fixture"))
    assert rejected["reason"] == "VERIFIER_REJECTED"
    assert "sk-secret-fixture" not in json.dumps(rejected)

    class Error:
        def generate(self, *args, **kwargs):
            raise RuntimeError("seeded-secret")

    outcome = process(bus, candidate(symbol="ETHUSDT"), backend=Error())
    assert outcome["reason"] == "BACKEND_ERROR" and outcome["card_b"] is None
    assert "seeded-secret" not in json.dumps(outcome)


def test_timeout_drops_late_output(bus):
    called, release, exited = Event(), Event(), Event()

    class Slow(FixtureAdvisoryBackend):
        def generate(self, prompt, **kwargs):
            called.set()
            try:
                release.wait(timeout=5)
                return super().generate(prompt, **kwargs)
            finally:
                exited.set()

    data = candidate()
    try:
        result = process(bus, data, backend=Slow(), policy=replace(GATE_POLICY, timeout_ms=50))
        assert result["reason"] == "BACKEND_TIMEOUT" and result["card_b"] is None
        assert called.wait(timeout=2) and not exited.is_set()
    finally:
        release.set()
    assert exited.wait(timeout=2)
    assert bus.outcome(data[0].event_id, now_ms=NOW)["reason"] == "BACKEND_TIMEOUT"


def test_source_tampering_denied_before_model_and_composer_preserves_core(bus):
    event, card, context = candidate()
    backend = Recorder()
    changed = card | {"card_context": {"quote": {"values": {"bidPrice": "2", "askPrice": "3"}}}}
    outcome = process(bus, (event, changed, context), backend=backend)
    assert outcome["reason"] == "SOURCE_BINDING" and backend.calls == []
    with pytest.raises(ValueError, match="EVENT_CARD_BINDING"):
        render_event_cards(changed, context, event)
    with pytest.raises(ValueError, match="EVENT_RADAR_BINDING"):
        render_event_cards(card, radar_response(card, TICK, regime="1D_DOWN|4H_RANGE"), event)


@pytest.mark.parametrize("setting", [None, {"enabled": True}, {"enabled": True, "model_requested": "gpt-test"}])
def test_runner_opt_in_fixture_and_default_off(field_fixture, monkeypatch, setting):
    dispatch, _, params = field_fixture
    state = params["state_dir"]
    config_path = state / "config.json"
    config = json.loads(config_path.read_bytes()) | {"event_bus": {"enabled": True}}
    if setting is not None:
        config["event_advisory"] = setting
    config_path.write_text(json.dumps(config))
    approved = SimpleNamespace(
        config_sha256=sha256(config_path.read_bytes()).hexdigest(),
        approved_destination="fixture-room", release_manifest_sha256="f" * 64, daily_limits=(10, 390, 540),
    )
    monkeypatch.setattr(dispatch, "validate_approval", lambda **_: approved)
    monkeypatch.setattr(dispatch, "_deliver_alerts", lambda *args, **kwargs: [])
    monkeypatch.setattr(cli, "s9_market_publication", lambda state_dir, scan: {
        "attempts": 39, "total_weight": 57, "retry": 0, "publication_sha256": digest([scan, TICK]),
    })
    journal = Journal(state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    root = cli.private_state(radar_state_path(state))

    def persist(tick, regime, scan):
        card = genuine_card(tick, scan=scan)
        with journal.connect(write=True) as db:
            card = journal.publish(db, card, [("PUBLICATION", {
                "status": "NO_SETUP", "evaluated_venue_ms": card["evaluated_ms"],
            })])
        context = radar_response(card, tick, regime=regime)["context"]
        write_sidecar(root, card["card_id"], json.dumps(make_envelope(card, context)).encode())
        return card

    persist(TICK - MS, "1D_UP|4H_RANGE", 1)

    def call(*args):
        assert args[:2] == ("quant", "scan")
        card = persist(TICK, "1D_DOWN|4H_RANGE", 2)
        return {
            "stage": "S3_PLAN_A", "lane": GENUINE, "retry": 0, "attempts": 39, "total_weight": 57,
            "scan": 2, "card_ids": [card["card_id"]],
            "symbol_errors": {"ETHUSDT": "KLINE_FINALITY", "SOLUSDT": "KLINE_FINALITY"},
            "radar_v2": {"scan": "PUBLISHED", "cards": [{"card_id": card["card_id"]}]},
        }

    result = dispatch.run_recurrence(
        timer_unit_path=params["approval_path"], state_dir=state, expected_uid=os.geteuid(),
        now=datetime.fromtimestamp(NOW / 1000, UTC), call=call, release_verifier=lambda *args: None,
    )
    path = root / "candidate_events.sqlite"
    if setting and setting.get("model_requested"):
        assert result["scan"] == "CONFIG_PREFLIGHT_BLOCKED" and not path.exists()
        return
    assert result["scan"] == "PUBLISHED", result
    if setting is None:
        assert "event_advisory_dry_run" not in result
        assert len(EventBus(path, BUS_POLICY).pending(now_ms=NOW)) == 1
    else:
        receipt, = result["event_advisory_dry_run"]
        assert receipt["status"] == "READY_FOR_DELIVERY"
        assert (receipt["advisory_status"], receipt["delivery_status"]) == ("VERIFIED", "READY_FOR_DELIVERY")
        assert receipt["advisory"]["core_market_status"] == "NO_SETUP"
        assert receipt["advisory"]["account_context_status"] == "UNAVAILABLE_LOCKED"
        assert receipt["card_b"] is not None
        assert EventBus(path, BUS_POLICY).pending(now_ms=NOW) == ()


def test_frozen_strategy_clock_and_runtime_dependency_boundary():
    for package in ("quant_core", "quant_agent_bridge"):
        for path in (REPO / "packages" / package / "src" / package).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_bytes())):
                if isinstance(node, ast.Import):
                    assert all(alias.name.split(".")[0] != "quant_research" for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    assert (node.module or "").split(".")[0] != "quant_research"
    kernels = REPO / "packages/quant_core/src/quant_core"
    for filename, expected in (FROZEN_B2_KERNEL_SHA256 | {
        "strategy_b2_adapter.py": "5e81e4ed144aca7b5eb052615fd44dbe5fb232f66eeb78c331e855660b53193a",
    }).items():
        assert sha256((kernels / filename).read_bytes()).hexdigest() == expected
    clock = REPO / "packages/quant_transport/src/quant_transport/clock.py"
    assert sha256(clock.read_bytes()).hexdigest() == FROZEN_CLOCK_SHA256


def test_authority_rechecked_after_model_before_dispatch(bus):
    event, card, context = candidate()
    backend = Recorder()
    bus.publish([event], now_ms=NOW)

    def recheck():
        if backend.calls:
            raise ValueError("revoked")
        return True

    gate = EventAdvisoryGate(bus, GATE_POLICY, backend)
    result = gate.run_one(clock_ms=lambda: NOW, load_card=lambda _: (card, context), authorized=recheck)
    assert len(backend.calls) == 1
    assert result == {
        "event_id": event.event_id, "status": "REJECTED", "reason": "AUTHORITY_CHANGED",
        "advisory_status": "NOT_GENERATED", "delivery_status": "NOT_SENT",
    }
    assert bus.outcome(event.event_id, now_ms=NOW)["advisory"] is None


def test_policy_event_age_rechecked_at_commit(bus):
    now = TICK + 299_000
    event, card, context = candidate()
    backend = Recorder()
    bus.publish([event], now_ms=now)
    moved = False

    def recheck():
        nonlocal moved
        if backend.calls:
            moved = True
        return True

    gate = EventAdvisoryGate(bus, GATE_POLICY, backend)
    result = gate.run_one(clock_ms=lambda: now + (1000 if moved else 0), load_card=lambda _: (card, context),
                          authorized=recheck)
    assert result == {
        "event_id": event.event_id, "status": "EXPIRED", "reason": "EVENT_STALE",
        "advisory_status": "NOT_GENERATED", "delivery_status": "NOT_SENT",
    }
    assert bus.outcome(event.event_id, now_ms=now + 1000)["advisory"] is None


def test_event_advisory_policy_keeps_dual_card_default_and_gates_unified_v4():
    default = EventAdvisoryPolicy()
    assert default.render_mode == "DUAL_CARD"
    assert default.advisory_version == "v1"
    with pytest.raises(ValueError, match="^INVALID_EVENT_ADVISORY_POLICY$"):
        EventAdvisoryPolicy(enabled=True, advisory_version="v1", render_mode="UNIFIED_PREMIUM_V4")
    with pytest.raises(ValueError, match="^INVALID_EVENT_ADVISORY_POLICY$"):
        EventAdvisoryPolicy(enabled=True, advisory_version="v2", render_mode="UNKNOWN_MODE")
    opt_in = EventAdvisoryPolicy(enabled=True, advisory_version="v2", render_mode="UNIFIED_PREMIUM_V4")
    assert opt_in.render_mode == "UNIFIED_PREMIUM_V4"
