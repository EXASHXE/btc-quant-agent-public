from datetime import datetime, timedelta, timezone
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from quant_core.cli import private_state, scan_lock
from quant_core.radar_runtime import active_symbols, radar_state_path
from quant_transport.routes import SourceBlocked
from quant_transport.scope import default_personal_config

SCRIPTS = Path(__file__).resolve().parents[2] / "infrastructure/s6-radar"
spec = importlib.util.spec_from_file_location("s5_recurrence_run_radar", SCRIPTS / "run_radar.py")
runner = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = runner
spec.loader.exec_module(runner)
policy = runner.load_sibling("cadence_policy")
DAY = datetime(2025, 1, 1, tzinfo=timezone.utc)


def test_tick_alignment_cost_grace_and_no_catchup():
    assert policy.current_tick(DAY + timedelta(seconds=14)) is None
    midnight = policy.current_tick(DAY + timedelta(seconds=15))
    assert midnight[1:] == ("NORMAL", True)
    assert policy.current_tick(DAY + timedelta(minutes=5, seconds=45))[1:] == ("ACTIVE", False)
    assert policy.current_tick(DAY + timedelta(minutes=5, seconds=46)) is None
    assert policy.current_tick(DAY + timedelta(minutes=15, seconds=16))[1:] == ("NORMAL", False)
    cost = policy.plan_cost(midnight[0], 5)
    assert (cost["requests"], cost["weight"]) == (39, 57)
    assert cost["routes"]["/fapi/v1/klines"] == {"gets": 15, "weight": 18}
    assert cost["families"] == {"FUNDING_SHARED": 3, "OI_HISTORY": 3}
    assert policy.plan_cost(midnight[0], 66)["weight"] == 240


def test_persistent_budgets_retry_fence_day_rollover(private_state):
    path = private_state / "ticks.sqlite"
    tick = int(DAY.timestamp() * 1000)
    cost = policy.plan_cost(tick, 5)
    assert policy.TickLedger(path).reserve(tick, cost, (1, 39, 57)) == "RESERVED"
    assert policy.TickLedger(path).reserve(tick, cost, (2, 78, 114)) == "ALREADY_PROCESSED"
    assert policy.TickLedger(path).reserve(tick + 300000, {}, (1, 39, 57), skip="SKIPPED_NO_ACTIVE") == "SKIPPED_NO_ACTIVE"
    assert policy.TickLedger(path).reserve(tick + 600000, cost, (1, 39, 57)) == "DAILY_BUDGET"
    assert policy.TickLedger(path).reserve(tick + 86_400_000, cost, (1, 39, 57)) == "RESERVED"
    assert policy.TickLedger(path).reserve(tick + 600000, cost, (1, 39, 57)) == "CLOCK_REGRESSION"
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT sum(cycles),sum(requests),sum(weight) FROM ticks").fetchone() == (2, 78, 114)


def test_active_only_fresh_nonexpired_and_latest():
    now = int(DAY.timestamp() * 1000)
    episode = {"episode_id": "episode-1", "expires_at_ms": now + 1, "trigger_deadline_ms": now}
    receipt = {"source_lane": "PERSONAL_PUBLIC_MARKET_GENUINE",
               "source_origin": "PERSONAL_TRANSPORT_V3", "source_published_venue_ms": now - 300000}
    card = {"symbol": "BTCUSDT", "episode_state": "CANDIDATE", "market_status": "WATCH",
            "evaluation_receipt": receipt, "evidence": receipt["source_lane"], "episode": episode,
            "episode_id": episode["episode_id"]}
    assert active_symbols([card], now) == ("BTCUSDT",)
    assert not active_symbols([card], now + 1)
    assert not active_symbols([card], now - 300001)
    assert not active_symbols([card, {**card, "market_status": "INVALID"}], now)
    assert not active_symbols([card], now + 2_000_000)
    assert not active_symbols([{**card, "evidence": "SYNTHETIC_QA_ONLY"}], now)


@pytest.fixture
def schedule(tmp_path, private_state):
    raw = json.dumps(default_personal_config() | {"transport_profile": {"mode": "DIRECT", "proxy_uri": None}})
    config = private_state / "config.json"
    config.write_text(raw)
    config.chmod(0o600)
    manifest = tmp_path / "RELEASE_MANIFEST.json"
    manifest.write_text("{}")
    approval = tmp_path / "approval.json"
    data = json.loads((SCRIPTS / "owner-approved.example.json").read_text())
    data.update(approved_destination="fixture-room", revoked=False,
                valid_from_utc="2025-01-01T00:00:00Z", valid_until_utc="2025-01-03T00:00:00Z",
                config_sha256=sha256(raw.encode()).hexdigest(),
                release_manifest_sha256=sha256(manifest.read_bytes()).hexdigest(),
                feishu_config_sha256="c" * 64)
    approval.write_text(json.dumps(data))
    timer = tmp_path / "quant-s6-radar.timer"
    timer.write_text((SCRIPTS / "quant-s6-radar.timer.in").read_text())

    def loaded(args, *, change=None):
        fields = {"LoadState": "loaded", "FragmentPath": str(timer), "DropInPaths": "", "NeedDaemonReload": "no",
                  "TimersCalendar": "{ OnCalendar=" + policy.CALENDAR + " ; next_elapse=fixture }",
                  "TimersMonotonic": "", "Unit": "quant-s6-radar.service",
                  "Persistent": "no", "AccuracyUSec": "1s", "RandomizedDelayUSec": "0"}
        return subprocess.CompletedProcess(args, 0, "\n".join(f"{k}={v}" for k, v in (fields | (change or {})).items()), "")

    return {"state_dir": private_state, "timer_unit_path": timer, "approval_path": approval,
            "release_manifest_path": manifest, "systemd_runner": loaded, "expected_uid": os.geteuid(),
            "release_verifier": lambda *_: None}, data


def test_entrypoint_idle_failure_release_pins_and_exclusive_lock(schedule):
    args, data = schedule
    start = DAY + timedelta(seconds=16)
    calls = []

    def dispatch(*cmd):
        calls.append(cmd)
        raise subprocess.CalledProcessError(2, cmd)

    res = runner.run_recurrence(**args, now=start + timedelta(minutes=5), call=dispatch)
    assert res["scan"] == "SKIPPED_NO_ACTIVE" and calls == []
    res = runner.run_recurrence(**args, now=start + timedelta(minutes=15), call=dispatch)
    assert res["scan"] == "FAILED_RESERVED" and len(calls) == 1
    assert "--radar-tick-ms" in calls[0] and "--radar-v2" in calls[0]
    assert runner.run_recurrence(**args, now=start + timedelta(minutes=15), call=dispatch)["scan"] == "ALREADY_PROCESSED"
    with scan_lock(private_state(radar_state_path(args["state_dir"]))):
        with pytest.raises(SourceBlocked, match="ACTIVE_SCAN_LOCKED"):
            runner.run_recurrence(**args, now=start + timedelta(minutes=30), call=dispatch)
    args["approval_path"].write_text(json.dumps(data | {"revoked": True}))
    with pytest.raises(runner.ApprovalError, match="revoked"):
        runner.run_recurrence(**args, now=start + timedelta(minutes=30), call=dispatch)


def test_v2_timer_drift_and_legacy_approval_rejected(schedule):
    args, data = schedule
    loaded = args.pop("systemd_runner")
    now = DAY + timedelta(seconds=16)
    with pytest.raises(runner.ApprovalError, match="timing or persistence"):
        runner.run_recurrence(**args, now=now, systemd_runner=lambda cmd: loaded(cmd, change={"Persistent": "yes"}))
    timer = args["timer_unit_path"]
    good = timer.read_text()
    timer.write_text(good.replace("AccuracySec=1s", "AccuracySec=60s"))
    with pytest.raises(runner.ApprovalError, match="directives drifted"):
        runner.run_recurrence(**args, now=now, systemd_runner=loaded)
    timer.write_text(good)
    args["approval_path"].write_text(json.dumps({key: data[key] for key in runner.REQUIRED_APPROVAL_KEYS}))
    with pytest.raises(runner.ApprovalError, match="schema mismatch"):
        runner.run_recurrence(**args, now=now, systemd_runner=loaded)


def test_active_follows_one_plan_and_deterministic_send_precedes_model_queue(schedule, monkeypatch):
    from quant_agent_bridge import proactive_analysis
    from quant_core.cli import Journal
    from quant_core.engine_v1 import base_card
    from quant_core.model import DEFAULT_POLICY, digest

    args, _ = schedule
    root = args["state_dir"]
    now = DAY + timedelta(minutes=5, seconds=16)
    tick = int(now.timestamp() * 1000) - 16000
    journal = Journal(root / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    episode = {"episode_id": "e" * 64, "symbol": "BTCUSDT", "group_id": "g" * 64,
               "frozen_at_ms": tick - 400_000, "expires_at_ms": tick + 600_000,
               "trigger_deadline_ms": tick + 300_000}
    lane = "PERSONAL_PUBLIC_MARKET_GENUINE"

    def card(stamp, scan, status):
        receipt = {"source_origin": "PERSONAL_TRANSPORT_V3", "source_lane": lane,
                   "source_published_venue_ms": stamp, "source_scan_id": scan,
                   "source_publication_sha256": "a" * 64, "source_lineage": "b" * 64,
                   "bar_cutoff_venue_ms": stamp - 1000}
        return base_card("BTCUSDT", stamp, receipt, card_id=digest([scan, status]), evidence=lane,
                         episode=episode, episode_id=episode["episode_id"], episode_state="CANDIDATE",
                         market_status=status, policy=DEFAULT_POLICY.data(), strategy_evaluated=True,
                         reasons=["INDEPENDENT_15M_PENDING"] if scan == 1 else ["TRIGGER_REVISION_CHANGED"])

    def publish(item, *, first=False):
        with journal.connect(write=True) as db:
            if first:
                journal.add_episode(db, episode)
            return journal.publish(db, item, [("PUBLICATION", {"status": item["market_status"],
                                                                "evaluated_venue_ms": item["evaluated_ms"]})])

    publish(card(tick - 285000, 1, "WATCH"), first=True)
    calls = []

    def call(command, *argv):
        calls.append(command)
        if command == "quant":
            current = publish(card(tick + 15500, 2, "WATCH"))
            return {"stage": "S3_PLAN_A", "lane": lane, "scan": 2, "retry": 0, "attempts": 39, "total_weight": 57,
                    "card_ids": [current["card_id"]], "radar_v2": {"scan": "PUBLISHED", "cards": [{"card_id": current["card_id"]}]}}
        return {"card_id": argv[argv.index("--card-id") + 1], "status": "SENT", "radar_v2": {"render": "V2"}}

    def enqueue(*_args, **_kwargs):
        calls.append("queue")
        raise ValueError("mock optional consumer failure")

    monkeypatch.setattr(proactive_analysis, "enqueue_scan", enqueue)
    outcome = runner.run_recurrence(**args, now=now, call=call)
    assert calls == ["quant", "quant-bridge", "queue"]
    assert outcome["delivery"][0]["state"] == "SENT" and outcome["analysis"] == "QUEUE_FAILED"


@pytest.mark.parametrize("effect", ["before_sender", "acked", "attempted", "failed"])
def test_semantic_reservation_recovers_exact_outbox_effect_and_never_resends(private_state, effect):
    from quant_agent_bridge.outbox import DeliveryKey, Outbox

    dest, card, card_hash = "fixture-room", "c" * 64, "d" * 64
    events = [{"id": "e" * 64, "code": "NEW_WATCH", "important": False}]
    path = private_state / "ticks.sqlite"
    ledger = policy.TickLedger(path)
    attempt, selected = ledger.reserve_alert(dest, card, card_hash, events)
    assert attempt and selected == events
    if effect != "before_sender":
        outbox = Outbox(private_state)
        key = DeliveryKey(card, dest, card_hash)
        assert outbox.claim(key) is None
        if effect == "acked":
            outbox.finish(key, "PROVIDER_ACK", "mock-message")
        elif effect == "failed":
            outbox.finish(key, "FAILED")
    reopened = policy.TickLedger(path)
    expected = {"acked": "SENT", "failed": "FAILED"}.get(effect, "UNKNOWN_DELIVERY")
    assert runner._reconcile_alerts(reopened, private_state, dest) == [{"card_id": card, "state": expected}]
    assert reopened.reserve_alert(dest, "f" * 64, card_hash, events) == (None, [])


def test_atomic_semantic_reservation_and_stop_on_unknown(private_state):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    ledger = policy.TickLedger(private_state / "ticks.sqlite")
    binding = SimpleNamespace(approved_destination="fixture-room", feishu_config_sha256="a" * 64)
    def event(char):
        return [{"id": char * 64, "code": "FIRST_EXECUTABLE", "important": True}]
    with ThreadPoolExecutor(max_workers=4) as workers:
        reservations = list(workers.map(
            lambda i: ledger.reserve_alert("other-room", f"{i:064x}", "c" * 64, event("e")), range(4),
        ))
    assert sum(attempt is not None for attempt, _ in reservations) == 1
    called = []
    def send(*args):
        called.append(args)
        return {"status": "UNKNOWN_DELIVERY", "card_id": "1" * 64, "radar_v2": {"render": "V2"}}
    selection = [({"card_id": "1" * 64}, event("2")), ({"card_id": "3" * 64}, event("4"))]
    entries = runner._deliver_alerts(ledger, private_state, selection, binding, lambda: binding, send)
    assert [entry["state"] for entry in entries] == ["UNKNOWN_DELIVERY", "NOT_ATTEMPTED"]
    entries = runner._deliver_alerts(ledger, private_state, selection[:1], binding, lambda: binding, send)
    assert len(called) == 1 and entries[0]["state"] == "SUPPRESSED_DUPLICATE_EFFECT"
