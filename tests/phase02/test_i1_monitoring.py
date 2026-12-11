"""Package I-1 vertical checks using synthetic state and a TLS loopback proxy."""

import ast
import json
import os
import sqlite3
import stat
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
from loopback import serve_proxy, serve_venue
from support import fresh_dir, scope_document, via_pty, write_scope
from test_runtime import pki, result_from_pty, worker
from test_s5_radar_runtime import field_fixture
from test_s6_bridge import make_envelope, make_market_context, write_sidecar

from quant_agent_bridge.candidate_events import classify_candidate_events
from quant_agent_bridge.context_reader import read_card_context
from quant_core import cli
from quant_core.admission import CausalAdapter
from quant_core.collector import GENUINE, ORIGIN_FIXTURE, ORIGIN_GENUINE, collect
from quant_core.engine_v1 import base_card
from quant_core.event_bus import EventBus, EventBusPolicy
from quant_core.fixtures import FixtureClock, FixtureTransport, fixture_reply
from quant_core.journal import Journal
from quant_core.model import DEFAULT_POLICY, STRATEGY, DecisionError, digest
from quant_core.monitoring_contracts import (
    ACCOUNT_CONTEXT_V1_JSON_SCHEMA,
    CANDIDATE_EVENT_V1_JSON_SCHEMA,
    LockedAccountContextProvider,
    validate_account_context_v1,
    validate_candidate_event_v1,
)
from quant_core.radar_runtime import radar_state_path
from quant_core.radar_snapshot import prune_card_context
from quant_core.reader import CoreJournalReader
from quant_transport.budget import BudgetLedger
from quant_transport.clock import TIMING_MODEL, Sample, VenueTime
from quant_transport.routes import KLINES, SYMBOLS, TIME, Request, SourceBlocked, parse_symbols
from quant_transport.scope import Budget, default_personal_config

__all__ = ['field_fixture', 'pki']

TEN = (*SYMBOLS, "BNBUSDT", "DOGEUSDT", "XRPUSDT", "ADAUSDT", "AVAXUSDT", "LINKUSDT", "LTCUSDT")
TICK = 1_735_689_600_000
MS = 300_000
REPO = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("invalid", [[], ["BTCUSDT"] * 2, [*TEN, "DOTUSDT"], ["btcUSDT"], ["AUSDT"], "BTCUSDT"])
def test_static_universe_and_request_allowlist(invalid):
    with pytest.raises(SourceBlocked, match="INVALID_SYMBOL_UNIVERSE"):
        parse_symbols(invalid)
    with pytest.raises(SourceBlocked, match="FORBIDDEN_SYMBOL"):
        Request("/fapi/v1/openInterest", {"symbol": "BNBUSDT"}).validate(5)


@pytest.mark.parametrize(("universe", "requests", "weight"), [(SYMBOLS, 39, 57), (TEN, 123, 183)])
def test_configured_cli_radar_and_b2_replay(private_state, capsys, universe, requests, weight):
    if universe != SYMBOLS:
        config = default_personal_config()
        config["symbols"] = list(universe)
        config["budget"].update(max_requests=requests)
        config["budget"]["rolling_60s"]["requests"] = requests
        path = private_state / "config.json"
        path.write_text(json.dumps(config))
        path.chmod(0o600)

    def command(*args):
        assert cli.main([*args, "--state", str(private_state)]) == 0
        return json.loads(capsys.readouterr().out)

    scan = command("scan", "--radar-v2")
    assert (scan["attempts"], scan["total_weight"], scan["retry"]) == (requests, weight, 0)
    assert len(scan["card_ids"]) == len(universe)
    assert all(row["cache"] == "INGESTED" for row in scan["radar_v2"]["cards"]), scan["radar_v2"]
    cards = command("cards")
    assert {card["symbol"] for card in cards} == set(universe)
    assert {card["strategy"] for card in cards} == {STRATEGY}
    for card in cards:
        context = read_card_context(radar_state_path(private_state), card, card_lane="SYNTHETIC", symbols=universe)
        assert context["context"]["symbol"] == card["symbol"]
        assert command("replay", "--card-id", card["card_id"])["status"] == "REPLAY_MATCH"


@pytest.mark.parametrize("error", ["missing_bar", "http_400", "all_missing", "global_status"])
def test_plan_isolates_local_body_errors_and_requalifies_next_cycle(private_state, error):
    clock = FixtureClock(TICK + 16_000)
    scope = cli.offline_scope("S3_PLAN_A", clock, TEN)
    ledger = BudgetLedger(private_state / "market_evidence.sqlite", clock=clock, boot="fixture")

    class Damaged(FixtureTransport):
        def send(self, spend, deadline):
            response = super().send(spend, deadline)
            request = spend.request
            if error == "global_status" and request.route == TIME:
                return fixture_reply({}, status=429)
            if request.route == KLINES and (
                error == "all_missing" or request.params["symbol"] == "DOGEUSDT"
            ):
                return (fixture_reply(None, status=400, headers=response.headers) if error == "http_400"
                        else fixture_reply([], headers=response.headers))
            return response

    if error in ("all_missing", "global_status"):
        code = "NO_QUALIFIED_SYMBOLS" if error == "all_missing" else "VENUE_COOLDOWN"
        with pytest.raises(SourceBlocked, match=code):
            collect(ledger, scope, Damaged(clock, TEN), origin=ORIGIN_FIXTURE)
        with ledger.connection() as db:
            assert db.execute("SELECT count(*) FROM publications").fetchone()[0] == 0
        return
    publication = collect(ledger, scope, Damaged(clock, TEN), origin=ORIGIN_FIXTURE)
    adapter = CausalAdapter(ledger.path)
    assert publication["attempts"] == 123 and publication["retry"] == 0
    assert set(publication["symbol_errors"]) == {"DOGEUSDT"}
    assert adapter.qualified_symbols(publication["scan"]) == tuple(s for s in TEN if s != "DOGEUSDT")
    with pytest.raises(DecisionError, match="UNQUALIFIED_SYMBOL"):
        adapter.read("DOGEUSDT")
    assert adapter.read("LTCUSDT").symbol == "LTCUSDT"

    next_clock = FixtureClock(TICK + 16_000 + MS)
    next_ledger = BudgetLedger(ledger.path, clock=next_clock, boot="next-test-window")
    new = collect(next_ledger, cli.offline_scope("S3_PLAN_A", next_clock, TEN),
                  FixtureTransport(next_clock, TEN), origin=ORIGIN_FIXTURE)
    assert adapter.read("DOGEUSDT", scan=new["scan"]).symbol == "DOGEUSDT"


def test_budgets_block_before_exceeding_caps(private_state, monkeypatch):
    from quant_transport import budget

    clock = FixtureClock()
    ledger = BudgetLedger(private_state / "market_evidence.sqlite", clock=clock, boot="fixture")
    scope = cli.offline_scope("S3_PLAN_A", clock, TEN)
    small = replace(scope, budget=Budget(39, 240, 123, 600, 10))
    with pytest.raises(SourceBlocked, match="PLAN_EXCEEDS_SCOPE"):
        collect(ledger, small, FixtureTransport(clock, TEN), origin=ORIGIN_FIXTURE)
    with ledger.connection() as db:
        assert db.execute("SELECT count(*) FROM debits").fetchone()[0] == 0

    monkeypatch.setattr(budget, "DAILY_REQUEST_LIMIT", 122)
    # The complete plan is blocked at the daily limit even though the scope
    # and the rolling minute can accommodate it.
    with pytest.raises(SourceBlocked, match="DAILY_REQUEST_CAP"):
        collect(ledger, scope, FixtureTransport(clock, TEN), origin=ORIGIN_FIXTURE)
    with ledger.connection() as db:
        assert db.execute("SELECT count(*) FROM debits").fetchone()[0] == 122


def test_local_proxy_reuses_one_verified_tls_tunnel(tmp_path, pki):
    ca, leaves = pki
    state, vault = (fresh_dir(tmp_path, name) for name in ("state", "scope"))
    with (
        serve_venue(leaves['good'], keep_alive=True) as venue,
        serve_proxy(venue.server_address[1]) as proxy,
    ):
        config = scope_document(ca, proxy.server_address[1], stage="S3_PLAN_A")
        path = write_scope(vault / "scope.json", config)
        result = result_from_pty(via_pty(worker(path, state)))
        assert len(proxy.records) == len(venue.snis) == 1
        assert len(venue.records) == result["attempts"] == 39
        assert result["retry"] == 0
    with sqlite3.connect(state / "market_evidence.sqlite") as db:
        proofs = [json.loads(raw)["tls"] for (raw,) in db.execute("SELECT response FROM debits")]
    assert all(proof["verification"] == "CERT_REQUIRED_AND_HOSTNAME" for proof in proofs)
    assert {proof["ca_bundle_sha256"] for proof in proofs} == {sha256(ca.read_bytes()).hexdigest()}


@pytest.mark.parametrize("witness", [1, 2])
def test_clock_uncertain_blocks_entire_scan(private_state, witness):
    assert TIMING_MODEL.max_clock_uncertainty_ms * 2 == 5000
    VenueTime(Sample(TICK, 0), TICK, TICK + 5000).check_width()

    class SlowWitness(FixtureTransport):
        witnesses = 0

        def send(self, spend, deadline):
            if spend.request.route == TIME:
                self.witnesses += 1
                if self.witnesses == witness:
                    self.clock.advance(5000)
            return super().send(spend, deadline)

    clock = FixtureClock()
    ledger = BudgetLedger(private_state / "market_evidence.sqlite", clock=clock, boot="fixture")
    transport = SlowWitness(clock)
    with pytest.raises(SourceBlocked, match="CLOCK_UNCERTAIN"):
        collect(ledger, cli.offline_scope("S3_PLAN_A", clock), transport, origin=ORIGIN_FIXTURE)
    with ledger.connection() as db:
        assert db.execute("SELECT count(*) FROM publications").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM debits").fetchone()[0] == (1 if witness == 1 else 39)


def genuine_card(tick, *, symbol="BTCUSDT", status="NO_SETUP", scan=1):
    stamp = tick + 16_100
    receipt = {
        "source_origin": ORIGIN_GENUINE, "source_lane": GENUINE, "source_scan_id": scan,
        "source_publication_sha256": digest([scan, tick]), "source_lineage": "e" * 64,
        "source_published_venue_ms": stamp, "bar_cutoff_venue_ms": tick + 16_000,
    }
    episode = "b" * 64 if status in ("WATCH", "EXECUTABLE") else None
    return base_card(symbol, stamp, receipt, card_id=digest([tick, symbol, status]), evidence=GENUINE,
                     market_status=status, strategy_evaluated=True, episode_id=episode, policy=DEFAULT_POLICY.data(),
        card_context={"quote": {"values": {"bidPrice": "100.01", "askPrice": "100.03"}},
                      "mark": {"values": {"markPrice": "100.02"}}})


def radar_response(card, tick, *, regime="1D_UP|4H_RANGE", sweep=None):
    context = make_market_context(card, namespace="LIVE_PUBLIC", basis="DURABLE_PUBLICATION", end_ms=tick)
    context["features"]["regime"]["values"]["regime_1d_4h"] = regime
    if sweep:
        context["features"]["flow"]["values"].update(latest_1h_sfp_side=sweep, latest_1h_sfp_status="SFP_CONFIRMED")
    return {"schema": "S6_CONTEXT_QUERY_V1", "card_id": card["card_id"], "symbol": card["symbol"],
            "as_of_ms": card["evaluated_ms"], "account": "UNAVAILABLE", "market_status": card["market_status"],
            "context": context, "reason": ""}


def setup_event(tick=TICK, *, symbol="BTCUSDT", status="WATCH"):
    card = genuine_card(tick, symbol=symbol, status=status)
    event, = classify_candidate_events(card, radar_response(card, tick), tick_ms=tick)
    return event


def test_candidate_schema_is_grounded_immutable_and_deterministic():
    event = setup_event()
    assert event == setup_event()
    assert event.market_status == event.event_type == "WATCH"
    assert event.market.bid_price == "100.01" and event.market.mark_price == "100.02"
    assert setup_event(status="EXECUTABLE").event_type == "EXECUTABLE"
    assert setup_event(TICK + MS).cooldown_key == event.cooldown_key
    assert setup_event(TICK + MS).event_id != event.event_id
    data = event.to_json_object()
    assert set(data) == set(CANDIDATE_EVENT_V1_JSON_SCHEMA["required"])
    assert validate_candidate_event_v1(json.loads(json.dumps(data))) == event
    with pytest.raises(FrozenInstanceError):
        event.radar.regime = None
    for tampered in (data | {"market_status": "NO_SETUP"}, data | {"event_type": "EXECUTABLE"},
                     data | {"source_publication_sha256": "0" * 64}, data | {"secret": "fixture"}):
        with pytest.raises(ValueError):
            validate_candidate_event_v1(tampered)


def test_structural_regime_and_confirmed_sweep_do_not_promote_no_setup():
    old = genuine_card(TICK - MS)
    card = genuine_card(TICK)
    prior = (old, radar_response(old, TICK - MS))
    current = radar_response(card, TICK, regime="1D_DOWN|4H_RANGE", sweep="SHORT")
    events = classify_candidate_events(card, current, tick_ms=TICK, previous=prior)
    assert [event.event_type for event in events] == ["REGIME_SHIFT", "LIQUIDITY_SHIFT"]
    assert {event.market_status for event in events} == {"NO_SETUP"}
    assert classify_candidate_events(card, current, tick_ms=TICK) == ()
    with pytest.raises(ValueError, match="CANDIDATE_TICK_BINDING"):
        classify_candidate_events(card, current, tick_ms=TICK + MS)


def test_locked_and_read_only_account_json_contract():
    locked = LockedAccountContextProvider().read()
    payload = locked.to_json_object()
    assert set(payload) == set(ACCOUNT_CONTEXT_V1_JSON_SCHEMA["required"])
    assert payload["status"] == "UNAVAILABLE_LOCKED"
    assert all(value is None for field, value in payload.items() if field not in {"schema", "status"})
    assert validate_account_context_v1(payload) == locked
    fresh = payload | {
        "status": "FRESH", "as_of_utc": "2025-01-01T00:00:00.000Z", "gross_exposure_usdt": "12.5",
        "net_exposure_usdt": "-2.5", "effective_leverage": "1.25", "initial_margin_usdt": "4",
        "available_margin_usdt": "40",
    }
    assert validate_account_context_v1(fresh).status == "FRESH"
    assert validate_account_context_v1(fresh | {"status": "STALE"}).status == "STALE"
    for bad in (payload | {"net_exposure_usdt": "3"}, fresh | {"uid": "fixture"},
                fresh | {"initial_margin_usdt": 1.0}, fresh | {"net_exposure_usdt": "-13"}):
        with pytest.raises(ValueError):
            validate_account_context_v1(bad)


def test_event_bus_modes_cooldown_ttl_capacity_and_restart(private_state):
    path = private_state / "events.sqlite"
    policy = EventBusPolicy(enabled=True, cooldown_seconds=600, ttl_seconds=60, max_pending=1,
                            max_rows=2, retention_seconds=900)
    event = setup_event()
    now = TICK + 20_000
    prev_umask = os.umask(0o777)
    try:
        bus = EventBus(path, policy)
    finally:
        os.umask(prev_umask)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert bus.publish([event], now_ms=now) == {event.event_id: "ENQUEUED"}
    next_symbol = setup_event(symbol="ETHUSDT")
    assert bus.publish([next_symbol], now_ms=now) == {next_symbol.event_id: "QUEUE_FULL"}
    restarted = EventBus(path, policy)
    assert restarted.publish([event], now_ms=now) == {event.event_id: "DUPLICATE"}
    assert restarted.pending(now_ms=now) == (event,)
    assert restarted.acknowledge(event.event_id, "DISPATCHED", now_ms=now)
    assert restarted.outcome(event.event_id, now_ms=now) == {
        "status": "DISPATCHED", "reason": None, "advisory": None,
        "advisory_status": "NOT_GENERATED", "delivery_status": "NOT_SENT",
    }
    assert not restarted.acknowledge(event.event_id, "REJECTED", now_ms=now)
    assert restarted.publish([next_symbol], now_ms=now) == {next_symbol.event_id: "ENQUEUED"}
    assert restarted.pending(now_ms=TICK + 60_000) == ()
    with sqlite3.connect(path) as db:
        assert dict(db.execute("SELECT symbol,status FROM candidate_events")) == {
            "BTCUSDT": "DISPATCHED", "ETHUSDT": "EXPIRED",
        }
    again = setup_event(TICK + MS)
    assert restarted.publish([again], now_ms=now + MS) == {again.event_id: "COOLDOWN"}
    assert restarted.publish([setup_event(symbol="SOLUSDT")], now_ms=now + MS).popitem()[1] == "STALE"
    full = setup_event(TICK + 2 * MS)
    assert restarted.publish([full], now_ms=now + 2 * MS) == {full.event_id: "HISTORY_FULL"}
    reusable = setup_event(TICK + 3 * MS)
    assert restarted.publish([reusable], now_ms=now + 3 * MS) == {reusable.event_id: "ENQUEUED"}
    path.chmod(0o644)
    with pytest.raises(ValueError, match="EVENT_BUS_FILE_PERMISSIONS"):
        restarted.pending(now_ms=now + 3 * MS)
    with pytest.raises(SourceBlocked, match="LEDGER_FILE_PERMISSIONS"):
        EventBus(path, policy)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_event_bus_atomic_batch_and_symlink(private_state):
    path = private_state / "events.sqlite"
    policy = EventBusPolicy(enabled=True)
    bus = EventBus(path, policy)
    event = setup_event()
    with pytest.raises(ValueError, match="CANDIDATE_EVENT_REQUIRED"):
        bus.publish([event, {}], now_ms=TICK + 20_000)
    assert bus.pending(now_ms=TICK + 20_000) == ()
    link = private_state / "link.sqlite"
    link.symlink_to(path)
    with pytest.raises(SourceBlocked, match="PROTECTED_DIRECTORY_OPEN_FAILED"):
        EventBus(link, policy)


def test_card_context_prune_applies_age_count_and_bytes(private_state):
    directory = private_state / "radar-v2" / "card-context"
    directory.parent.mkdir(mode=0o700)
    directory.mkdir(mode=0o700)
    day = 86_400_000
    files = []
    for i, age, size in ((1, 7 * day, 2), (2, 90, 2), (3, 80, 6), (4, 70, 2), (5, 60, 2)):
        path = directory / f"{i:064x}.json"
        path.write_bytes(b"x" * size)
        os.utime(path, ns=((TICK - age) * 1_000_000,) * 2)
        files.append(path)
    target = private_state / "unrelated"
    target.write_text("outside")
    symlink = directory / f"{6:064x}.json"
    symlink.symlink_to(target)
    unrelated = directory / "README.json"
    unrelated.touch()
    assert prune_card_context(private_state, now_ms=TICK, max_files=3, max_bytes=6) == 2
    assert [path.exists() for path in files] == [False, True, False, True, True]
    assert prune_card_context(private_state, now_ms=TICK, max_files=2, max_bytes=6) == 1
    assert symlink.is_symlink() and target.read_text() == "outside" and unrelated.exists()
    assert prune_card_context(private_state, now_ms=TICK, max_files=2, max_bytes=6) == 0


@pytest.mark.parametrize("enabled", [False, True])
def test_successful_scheduled_scan_wires_exact_card_events(field_fixture, monkeypatch, enabled):
    dispatch, _, params = field_fixture
    state = params["state_dir"]
    config_path = state / "config.json"
    config = json.loads(config_path.read_bytes())
    config.update(event_bus={"enabled": enabled})
    config_path.write_text(json.dumps(config))
    pin = sha256(config_path.read_bytes()).hexdigest()
    approved = SimpleNamespace(config_sha256=pin, approved_destination="fixture-room",
                               release_manifest_sha256="f" * 64, daily_limits=(10, 390, 540))
    monkeypatch.setattr(dispatch, "validate_approval", lambda **_: approved)
    monkeypatch.setattr(dispatch, "_deliver_alerts", lambda *args, **kwargs: [])
    monkeypatch.setattr(cli, "s9_market_publication",
                        lambda state_dir, scan: {"attempts": 39, "total_weight": 57, "retry": 0,
                                                 "publication_sha256": digest([scan, TICK])})
    journal = Journal(state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    root = cli.private_state(radar_state_path(state))

    def persist(tick, regime, scan):
        card = genuine_card(tick, scan=scan)
        with journal.connect(write=True) as db:
            card = journal.publish(db, card, [("PUBLICATION", {"status": "NO_SETUP", "evaluated_venue_ms": card["evaluated_ms"]})])
        context = radar_response(card, tick, regime=regime)["context"]
        env = make_envelope(card, context)
        write_sidecar(root, card["card_id"], json.dumps(env).encode())
        return card

    persist(TICK - MS, "1D_UP|4H_RANGE", 1)
    now = datetime.fromtimestamp((TICK + 35_000) / 1000, UTC)

    def call(*args):
        assert args[:2] == ("quant", "scan")
        card = persist(TICK, "1D_DOWN|4H_RANGE", 2)
        return {"stage": "S3_PLAN_A", "lane": GENUINE, "retry": 0, "attempts": 39, "total_weight": 57,
                "scan": 2, "card_ids": [card["card_id"]], "symbol_errors": {"ETHUSDT": "KLINE_FINALITY",
                                                                         "SOLUSDT": "KLINE_FINALITY"},
                "radar_v2": {"scan": "PUBLISHED", "cards": [{"card_id": card["card_id"]}]}}

    result = dispatch.run_recurrence(
        timer_unit_path=params["approval_path"], state_dir=state, expected_uid=os.geteuid(), now=now,
        call=call, release_verifier=lambda *args: None,
    )
    assert result["scan"] == "PUBLISHED", result
    bus_file = root / "radar_ops.sqlite"
    assert bus_file.exists()
    with sqlite3.connect(bus_file) as db:
        has_bus_table = db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='candidate_events'"
        ).fetchone() is not None
    assert has_bus_table is enabled
    if enabled:
        bus = EventBus(bus_file, EventBusPolicy(enabled=True))
        event, = bus.pending(now_ms=TICK + 35_000)
        assert event.event_type == "REGIME_SHIFT"
        assert event.source_card_id == CoreJournalReader(state / "decision.sqlite").cards()[-1]["card_id"]
        assert result["candidate_events"] == {event.event_id: "ENQUEUED"}


def test_no_research_imports_in_runtime_packages():
    for package in ("quant_core", "quant_agent_bridge"):
        for module in (REPO / "packages" / package / "src" / package).rglob("*.py"):
            for node in ast.walk(ast.parse(module.read_bytes())):
                if isinstance(node, ast.Import):
                    assert all(alias.name.split(".")[0] != "quant_research" for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    assert (node.module or "").split(".")[0] != "quant_research"


def test_event_bus_concurrent_instances_deduplicate(private_state):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    path = private_state / "events.sqlite"
    policy = EventBusPolicy(enabled=True)
    event = setup_event()
    ready = Barrier(2)

    def publish():
        bus = EventBus(path, policy)
        ready.wait(timeout=5)
        return bus.publish([event], now_ms=TICK + 20_000)[event.event_id]

    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(publish) for _ in range(2)]
        assert sorted(task.result(timeout=10) for task in tasks) == ["DUPLICATE", "ENQUEUED"]
    assert EventBus(path, policy).pending(now_ms=TICK + 20_000) == (event,)


def test_dynamic_daily_reservation_and_alternate_cadence(field_fixture):
    dispatch, _, params = field_fixture
    policy = dispatch.load_sibling("cadence_policy")
    template = (REPO / "infrastructure/s6-radar/quant-s6-radar.timer.in").read_text()
    assert "[Install]\nWantedBy=timers.target" in template
    timer = params["approval_path"].with_name("fixed.timer")
    timer.write_text(template.replace(dispatch.CADENCE_ONCALENDAR["15m-5m"],
                                     dispatch.CADENCE_ONCALENDAR["30m-30m"]))
    assert dispatch.resolve_timer_cadence(timer) == "30m-30m"
    off_grid = datetime.fromtimestamp((TICK + 15 * 60_000 + 15_000) / 1000, UTC)
    assert policy.current_tick(off_grid)[1] == "NORMAL"
    assert policy.current_tick(off_grid, normal_minutes=30, active_minutes=30) is None
    cost = policy.plan_cost(TICK, 5, TEN)
    assert (cost["requests"], cost["weight"]) == (123, 183)
    ledger = policy.TickLedger(params["state_dir"] / "scheduled.sqlite")
    assert ledger.reserve(TICK, cost, (4, 246, 345)) == "RESERVED"
    assert ledger.reserve(TICK + MS, cost, (4, 246, 345)) == "DAILY_BUDGET"
    assert ledger.reserve(TICK + 86_400_000, cost, (4, 246, 345)) == "RESERVED"
