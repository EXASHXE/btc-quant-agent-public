"""Offline Wave II-A collection, circuit, scorecard and telemetry gates."""

import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace

import pytest
from test_i1_monitoring import TICK, genuine_card, setup_event
from test_s5_radar_runtime import field_fixture

from quant_core import cli
from quant_core.admission import CausalAdapter
from quant_core.collection_planner import (
    FULL_FALLBACK,
    GAP_REPAIR,
    INCREMENTAL,
    WARM_BARS,
    CollectionPlanner,
    completed_end,
)
from quant_core.collector import ORIGIN_FIXTURE, collect
from quant_core.event_bus import EventBus, EventBusPolicy
from quant_core.fixtures import FixtureClock, fixture_reply, make_body
from quant_core.journal import Journal
from quant_core.model import DEFAULT_POLICY
from quant_core.monitoring_contracts import utc_timestamp
from quant_core.prospective_scorecard import (
    SIGNALS,
    TRADES,
    ActualTrade,
    CausalOutcome,
    ProspectiveScorecard,
    ProspectiveSignal,
)
from quant_core.radar_runtime import radar_state_path
from quant_core.rolling_cache import RollingCache
from quant_core.runtime_telemetry import CycleTelemetry, RuntimeTelemetry
from quant_transport.budget import BudgetLedger
from quant_transport.routes import INTERVALS, SourceBlocked
from quant_transport.scope import TransportProfile, default_personal_config
from quant_transport.transport_v3 import TransportV3

__all__ = ['field_fixture']


def _fixture_budget(state):
    config = default_personal_config()
    config["budget"]["rolling_60s"]["requests"] = 160
    path = state / "config.json"
    path.write_text(json.dumps(config))
    path.chmod(0o600)


def test_incremental_durable_replay_without_cache(private_state, capsys):
    _fixture_budget(private_state)
    args = ["scan", "--radar-v2", "--state", str(private_state)]
    assert cli.main(args) == 0
    cold = json.loads(capsys.readouterr().out)
    assert (cold["attempts"], cold["total_weight"]) == (39, 57)
    assert cli.main(args) == 0
    warm = json.loads(capsys.readouterr().out)
    assert warm["cache_mode"] == INCREMENTAL
    assert (warm["attempts"], warm["total_weight"], warm["retry"]) == (27, 42, 0)
    assert all(card["cache"] == "INGESTED" for card in warm["radar_v2"]["cards"])
    cache = RollingCache(radar_state_path(private_state), "RESEARCH_OFFLINE")
    cache.path.rename(cache.path.with_suffix(".away"))
    market = CausalAdapter(private_state / "market_evidence.sqlite").read("BTCUSDT", scan=warm["scan"])
    assert all(len(bars) == WARM_BARS for bars in market.bars.values())
    assert len(market.source["reused_kline_receipts"]) == 477
    assert cli.main(["replay", "--state", str(private_state), "--card-id", warm["card_ids"][0]]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "REPLAY_MATCH"
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["attempts"] == 39


def test_gap_repair_and_cache_anomalies(private_state, capsys):
    _fixture_budget(private_state)
    args = ["scan", "--radar-v2", "--state", str(private_state)]
    assert cli.main(args) == 0
    capsys.readouterr()
    cache = RollingCache(radar_state_path(private_state), "RESEARCH_OFFLINE")
    width = INTERVALS["5m"]
    first_end = completed_end("5m", TICK + 120_000)
    gap_open = first_end - 6 * width
    with sqlite3.connect(cache.path) as db:
        db.execute("DELETE FROM versions WHERE symbol='BTCUSDT' AND frame='5m' AND open_ms=?", (gap_open,))
    cutoff = TICK + 420_000
    end = completed_end("5m", cutoff)
    with cache.snapshot() as snapshot:
        planner = CollectionPlanner(snapshot)
        gap = planner.frame("BTCUSDT", "5m", end - WARM_BARS * width, end, cutoff)
        assert gap.mode == GAP_REPAIR and gap.watermark_ms == first_end and gap.freshness_ms == width
        assert [(r.params["startTime"], r.params["limit"]) for r in gap.requests] == [(gap_open, 1), (first_end, 1)]
        stale_end = end + 6 * width
        assert planner.frame("BTCUSDT", "5m", stale_end - WARM_BARS * width, stale_end,
                             cutoff + 6 * width).mode == FULL_FALLBACK
        earlier = first_end - width
        assert planner.frame("BTCUSDT", "5m", earlier - WARM_BARS * width, earlier,
                             first_end).mode == FULL_FALLBACK
    assert cli.main(args) == 0
    repaired = json.loads(capsys.readouterr().out)
    assert (repaired["cache_mode"], repaired["attempts"]) == (GAP_REPAIR, 28)
    assert cli.main(["replay", "--state", str(private_state), "--card-id", repaired["card_ids"][0]]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "REPLAY_MATCH"

    with sqlite3.connect(cache.path) as db:
        db.execute("UPDATE versions SET row_sha=? WHERE symbol='BTCUSDT' AND frame='1d'", ("0" * 64,))
    assert cli.main(args) == 0
    fallback = json.loads(capsys.readouterr().out)
    assert fallback["cache_mode"] == FULL_FALLBACK


def test_proxy_breaker_survives_new_transport_and_blocks_before_debit(private_state, monkeypatch):
    clock = FixtureClock()
    ledger = BudgetLedger(private_state / "market.sqlite", clock=clock, boot="proxy-test")
    profile = TransportProfile("EXPLICIT_LOCAL_PROXY", "http://127.0.0.1:3128")
    monkeypatch.setattr("quant_transport.transport_v3.pinned_context", lambda *args: None)
    states = []
    connected = []

    def run(*, fail):
        scope = replace(cli.offline_scope("S2_CANARY", clock), transport_profile=profile)
        wire = TransportV3(SimpleNamespace(check=lambda: None, scope=scope))

        def connect(_):
            connected.append(True)
            if fail:
                raise OSError("fixture failure")

        def reply(payload, _):
            route = payload.split()[1].decode()
            return fixture_reply(make_body(route, {}, clock.venue_ms), headers={"x-mbx-used-weight-1m": "4"})

        start = wire.begin_scan

        def begin(ledger):
            state = start(ledger)
            states.append(state)
            return state

        wire.begin_scan, wire._connect, wire._request = begin, connect, reply
        return collect(ledger, scope, wire, origin=ORIGIN_FIXTURE)

    for _ in range(2):
        with pytest.raises(SourceBlocked, match="TLS_OR_WIRE_FAILURE"):
            run(fail=True)
    with pytest.raises(SourceBlocked, match="PROXY_BREAKER_OPEN"):
        run(fail=False)
    assert len(connected) == 2 and states == ["CLOSED", "CLOSED"]
    with ledger.connection() as db:
        assert db.execute("SELECT count(*) FROM debits").fetchone()[0] == 2
    clock.advance(60_000)
    with pytest.raises(SourceBlocked, match="TLS_OR_WIRE_FAILURE"):
        run(fail=True)
    assert states[-1] == "HALF_OPEN"
    clock.advance(59_999)
    with pytest.raises(SourceBlocked, match="PROXY_BREAKER_OPEN"):
        run(fail=False)
    clock.advance(1)
    assert run(fail=False)["proxy_breaker_state"] == "CLOSED"
    assert states[-1] == "HALF_OPEN"


def test_scorecard_pre_filter_capture_and_completion(field_fixture, monkeypatch):
    dispatch, _, params = field_fixture
    state = params["state_dir"]
    path = radar_state_path(state) / "prospective_scorecard.sqlite"
    config_path = state / "config.json"
    config = json.loads(config_path.read_bytes()) | {"event_bus": {"enabled": True}}
    config_path.write_text(json.dumps(config))
    card = genuine_card(TICK, status="WATCH", scan=1)
    card.update(episode={"direction": "LONG", "expires_at_ms": TICK + 900_000},
                plan={"entry_fill": "100", "hard_stop": "90", "fee_rate_each_side": "0.0005",
                      "targets": [{"label": "TP1", "price": "110"}]})
    Journal(state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)

    class Reader:
        def __init__(self, _):
            pass

        def cards(self):
            return []

        def card(self, _):
            return card

    approved = SimpleNamespace(config_sha256=sha256(config_path.read_bytes()).hexdigest(), approved_destination="test",
                               release_manifest_sha256="a" * 64, daily_limits=(10, 390, 540))
    monkeypatch.setattr(dispatch, "validate_approval", lambda **_: approved)
    monkeypatch.setattr(dispatch, "_deliver_alerts", lambda *_args, **_kwargs: [])
    root = cli.private_state(path.parent)
    bus = EventBus(root / "candidate_events.sqlite", EventBusPolicy.parse({"enabled": True}))
    previous = setup_event(TICK - 300_000)
    assert bus.publish((previous,), now_ms=TICK - 270_000) == {previous.event_id: "ENQUEUED"}
    current = setup_event(TICK)
    monkeypatch.setattr("quant_core.reader.CoreJournalReader", Reader)
    monkeypatch.setattr(cli, "s9_market_publication", lambda *args: {
        "attempts": 39, "total_weight": 57, "retry": 0,
        "publication_sha256": card["evaluation_receipt"]["source_publication_sha256"],
    })

    def classify(*args, **kwargs):
        with sqlite3.connect(path) as db:
            assert db.execute(f"SELECT outcome_status FROM {SIGNALS}").fetchall() == [("PENDING",)]
        return (current,)

    monkeypatch.setattr("quant_agent_bridge.candidate_events.scan_candidate_events", classify)

    def call(*_):
        return {"stage": "S3_PLAN_A", "lane": card["evidence"], "retry": 0, "attempts": 39, "total_weight": 57,
                "scan": 1, "card_ids": [card["card_id"]], "symbol_errors": {"ETHUSDT": "TEST", "SOLUSDT": "TEST"},
                "radar_v2": {"scan": "PUBLISHED", "cards": [{"card_id": card["card_id"]}]}}

    result = dispatch.run_recurrence(timer_unit_path=params["approval_path"], state_dir=state, call=call,
                                     expected_uid=params["expected_uid"], release_verifier=lambda *_: None,
                                     now=datetime.fromtimestamp((TICK + 35_000) / 1000, UTC))
    assert result.get("prospective_samples_captured") == 1, result
    assert result["candidate_events"] == {current.event_id: "COOLDOWN"}
    assert path.stat().st_mode & 0o777 == 0o600
    scorecard = ProspectiveScorecard(path)
    signal = ProspectiveSignal.from_card(card, TICK)
    assert scorecard.capture((signal,)) == 0
    with pytest.raises(ValueError, match="IDENTITY_CONFLICT"):
        scorecard.capture((replace(signal, entry_price="101"),))
    outcome = CausalOutcome("COMPLETED", utc_timestamp(TICK + 900_000), "100", "-20", None, "MFE_MAE_OBSERVATION")
    assert scorecard.complete(signal.sample_id, outcome) is True
    assert scorecard.complete(signal.sample_id, outcome) is False
    with pytest.raises(ValueError, match="ALREADY_TERMINAL"):
        scorecard.complete(signal.sample_id, replace(outcome, mfe_bps="200"))
    with pytest.raises(ValueError, match="OUTCOME_BASIS"):
        replace(outcome, hypothetical_net_return_bps="100")
    assert scorecard.reconcile(ActualTrade("trade-fixture", signal.sample_id, "BTCUSDT", "LONG", signal.created_utc,
                                           outcome.completed_utc, "-5", "HUMAN_LOGGED"))
    with sqlite3.connect(path) as db:
        assert {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")} == {SIGNALS, TRADES}
        assert db.execute(f"SELECT mfe_bps,hypothetical_net_return_bps FROM {SIGNALS}").fetchone() == ("100", None)
        assert db.execute(f"SELECT realized_net_pnl_usdt FROM {TRADES}").fetchone() == ("-5",)
        with pytest.raises(sqlite3.IntegrityError, match="IMMUTABLE_SIGNAL"):
            db.execute(f"UPDATE {SIGNALS} SET entry_price='200'")
    telemetry_path = path.with_name("runtime_telemetry.sqlite")
    with sqlite3.connect(telemetry_path) as db:
        assert db.execute("SELECT requests_used,weight_used,event_bus_depth,llm_calls_used FROM runtime_cycles"
                          ).fetchone() == (39, 57, 1, 0)


def test_telemetry_retention(private_state):
    path = private_state / "cycles.sqlite"
    recorder = RuntimeTelemetry(path, retention=3)
    for minutes in range(6):
        recorder.record(CycleTelemetry(utc_timestamp(TICK + minutes * 60_000), minutes, 27, 42,
                                      INCREMENTAL, "CLOSED", 2, 17, 1, '{"SENT":1}', 1560))
    assert path.stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT duration_ms FROM runtime_cycles ORDER BY id").fetchall() == [(3,), (4,), (5,)]
