"""Offline parity and read-only projection tests for Wave II P1."""

from dataclasses import replace
from datetime import UTC, datetime
import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from quant_agent_bridge.facade import AgentFacade, BridgeError
from quant_agent_bridge.manual_journal import ManualTradeJournal
from quant_agent_bridge.opportunity_watchlist import OpportunityWatchlist
from quant_agent_bridge.read_projection import PrivateReadProjectionV1
from quant_agent_bridge.stage8_facade import Stage8Facade
from quant_agent_bridge.trade_memory import TradeMemory
from quant_core import cli
from quant_core.account_context import AccountContextCache, AccountSnapshot, PositionExposureV1
from quant_core.collector import ORIGIN_FIXTURE, collect
from quant_core.exchange_history import ExchangeHistoryStore
from quant_core.fixtures import FixtureClock, FixtureTransport
from quant_core.model import STRATEGY
from quant_core.monitoring_contracts import ACCOUNT_SCHEMA, AccountContextV1, utc_timestamp
from quant_core.observability_views import CycleLineageStatusV1
from quant_core.plan_manifest import NOMINAL_CUTOFF_MS, NominalPlanManifestV1
from quant_core.prospective_scorecard import CausalOutcome, ProspectiveScorecard, ProspectiveSignal
from quant_core.radar_runtime import radar_state_path
from quant_core.regime_router import SHADOW_STRATEGY_IDS
from quant_core.rolling_cache import RollingCache
from quant_core.runtime_telemetry import CycleTelemetry, RuntimeTelemetry, RuntimeTelemetryViewV1, read_operational_summary
from quant_core.shadow_strategies import SHADOW_SIGNAL_REASON
from quant_core.strategy_runtime import FixtureInputProvider, StrategyRuntime
from quant_core.strategy_selection import SelectionManager
from quant_transport import layer2
from quant_transport.budget import BudgetLedger
from quant_transport.layer2_store import ACCOUNT_CAPTURE, Layer2Store
from quant_transport.routes import DAILY_USE_SYMBOLS, FAMILIES, KLINES, SYMBOLS, SourceBlocked
from quant_transport.scope import TransportProfile

from test_i3_layer2_readonly_account import Clock
from test_s5_cadence import policy as cadence_policy, runner as radar
from test_s9_strategy_runtime import _make_generation_for_cycle, _private_dir
from test_w2a_incremental_and_telemetry import _fixture_budget
from test_w2b2_daily_use_mvp import ACTOR_REF, NOW, START, SYMBOL, THROUGH, _wire_rows
from test_w2b1_triage_sizing_llm_guardian import _triage_card

TICK = 1_735_689_600_000
PUBLICATION = "a" * 64


def test_nominal_manifest_and_cacheless_replay(private_state, capsys):
    clock = FixtureClock(NOMINAL_CUTOFF_MS)
    scope = cli.offline_scope("S3_PLAN_A", clock)
    full = NominalPlanManifestV1.for_scope(scope)
    canary = NominalPlanManifestV1.for_scope(cli.offline_scope("S2_CANARY", clock))
    assert len(full.requests) == 39 and full.total_weight == 57
    assert canary.requests == full.requests[:2] and canary.weights == full.weights[:2]
    assert full.requests[6].data()["params"] == {
        "symbol": "BTCUSDT", "interval": "5m", "limit": 64,
        "startTime": TICK - 64 * 300_000, "endTime": TICK - 300_000,
    }

    with pytest.raises(SourceBlocked, match="INVALID_SYMBOL_UNIVERSE"):
        NominalPlanManifestV1.for_scope(replace(scope, symbols=("invalid!",)))
    with pytest.raises(SourceBlocked, match="PLAN_EXCEEDS_SCOPE"):
        collect(SimpleNamespace(clock=clock), replace(scope, budget=replace(scope.budget, max_weight=56)),
                FixtureTransport(clock), origin=ORIGIN_FIXTURE)

    _fixture_budget(private_state)
    args = ["scan", "--radar-v2", "--state", str(private_state)]
    assert cli.main(args) == 0
    cold = json.loads(capsys.readouterr().out)
    assert (cold["attempts"], cold["total_weight"]) == (len(full.requests), full.total_weight)
    assert cli.main(args) == 0
    warm = json.loads(capsys.readouterr().out)
    assert (warm["cache_mode"], warm["attempts"], warm["total_weight"]) == ("INCREMENTAL", 27, 42)
    cache = RollingCache(radar_state_path(private_state), "RESEARCH_OFFLINE")
    cache.path.rename(cache.path.with_suffix(".away"))
    assert cli.main(["replay", "--state", str(private_state), "--card-id", warm["card_ids"][0]]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "REPLAY_MATCH"


def test_runtime_view_distinguishes_missing_counters_and_measured_zero(private_state):
    path = private_state / "telemetry.sqlite"
    assert RuntimeTelemetryViewV1.read_recent(path) == () and not path.exists()
    db = RuntimeTelemetry(path)
    db.record(CycleTelemetry(utc_timestamp(TICK), 17, None, 0, "FULL_FALLBACK", "CLOSED",
                             0, None, 0, '{"SENT":1}', None))
    before = path.read_bytes()
    view, = RuntimeTelemetryViewV1.read_recent(path, limit=1)
    data = view.to_json_object()
    assert data["schema"] == "RUNTIME_TELEMETRY_VIEW_V1"
    assert data["requests_used"] is data["provider_latency_ms"] is None
    assert data["weight_used"] == data["llm_calls_used"] == 0
    assert data["delivery_outcomes"] == {"SENT": 1}
    assert path.read_bytes() == before


@pytest.mark.parametrize("symbols", (SYMBOLS, DAILY_USE_SYMBOLS))
@pytest.mark.parametrize("debit", (1, 5, 17))
def test_plan_cost_preserves_validated_routes_and_cutoff(symbols, debit):
    cutoff = NOMINAL_CUTOFF_MS + 3_600_000
    plan = NominalPlanManifestV1.for_plan("S3_PLAN_A", cutoff, symbols, debit)
    # Collector wire order is the reference, including the repeated clock route.
    requests = (*cadence_policy.CANARY, *cadence_policy.plan_a(cutoff, symbols))
    assert plan.requests == requests
    cost = cadence_policy.plan_cost(cutoff, debit, symbols)
    routes, families = {}, Counter()
    for request in requests:
        row = routes.setdefault(request.route, {"gets": 0, "weight": 0})
        row["gets"] += 1
        row["weight"] += request.validate(debit, symbols)[0]
        if request.route in FAMILIES:
            families[FAMILIES[request.route][0]] += 1
    assert list(cost["routes"].items()) == list(routes.items())
    assert cost["families"] == families
    assert (cost["requests"], cost["weight"]) == (len(requests), sum(row["weight"] for row in routes.values()))
    scope = cli.offline_scope("S2_CANARY", FixtureClock(), symbols)
    assert NominalPlanManifestV1.for_scope(scope).requests == requests[:2]
    for selector, hourly_bars in (((), 32), (None, 168)):
        selected = NominalPlanManifestV1.for_plan("S3_PLAN_A", cutoff, symbols, debit, warmup_frames=selector)
        assert {r.params["limit"] for r in selected.requests
                if r.route == KLINES and r.params["interval"] == "1h"} == {hourly_bars}
    with pytest.raises(SourceBlocked):
        cadence_policy.plan_cost(1, debit, symbols)


def test_operational_summary_matches_only_unique_durable_collections(private_state):
    store = RuntimeTelemetry(private_state / "telemetry.sqlite")
    ledger = BudgetLedger(private_state / "public.sqlite", clock=FixtureClock(), boot="summary")
    expected = []

    def tick(requests, weight, mode, outcome, *, duration=10_000):
        stamp = TICK + 300_000 * len(expected)
        store.record(CycleTelemetry(utc_timestamp(stamp), duration, requests, weight, mode, "UNKNOWN",
                                    None, None, None, "{}", None))
        expected.append(outcome)
        return stamp

    def seed(stamp, weights, mode=None, *, state="COMPLETE", late=False, reused=()):
        with ledger.connection(write=True) as db:
            started = stamp + 20_000
            scan = db.execute(
                "INSERT INTO runs(run_id, scope_sha, stage, origin, scope, started_ms, state) "
                "VALUES(hex(randomblob(8)), '', 'S3_PLAN_A', 'PERSONAL_TRANSPORT_V3', '{}', ?, ?)",
                (started, state),
            ).lastrowid
            db.executemany("INSERT INTO debits(scan,route,request,weight,boot,wall,mono) "
                           "VALUES(?,'','{}',?,'fixture',?,0)", [(scan, w, started) for w in weights])
            if state == "COMPLETE":
                payload = {"attempts": len(weights), "total_weight": sum(weights)}
                if mode:
                    payload["collection"] = {"mode": mode, "reused": reused}
                wall = started + (90_000 if late else 123)
                db.execute("INSERT INTO publications VALUES(?,?,?,?,?)",
                           (scan, wall, json.dumps(payload), "fixture", json.dumps({"wall_ms": wall})))

    cold, warm, gap = "FULL_FALLBACK", "INCREMENTAL", "GAP_REPAIR"
    for _ in range(4):
        tick(0, 0, cold, "SKIPPED_ZERO_REQUESTS")
    seed(tick(1, 1, cold, "INCOMPLETE"), [1], state="FAILED")
    seed(tick(63, 93, cold, cold), [2] * 30 + [1] * 33, cold)
    seed(tick(48, 73, warm, warm), [2] * 25 + [1] * 23, warm, reused=[[1, TICK]])
    tick(None, None, cold, "COUNTERS_UNAVAILABLE")
    seed(tick(2, 2, gap, gap), [1, 1], gap, reused=[[1, TICK]])
    seed(tick(2, 2, cold, cold), [1, 1], cold, reused=[[1, TICK]])
    seed(tick(2, 2, cold, "UNCONFIRMED"), [1, 1])  # Old publication without manifest.
    seed(tick(2, 2, cold, "UNCONFIRMED"), [1, 1], cold, late=True)
    seed(tick(2, 2, warm, "UNCONFIRMED"), [1, 1], cold)
    seed(tick(2, 2, cold, "UNCONFIRMED"), [1, 2], cold)
    stamp = tick(2, 2, cold, "AMBIGUOUS")
    seed(stamp, [1, 1], cold)
    seed(stamp, [1], state="FAILED")
    before = [path.read_bytes() for path in (store.path, ledger.path)]
    summary = read_operational_summary(store.path, ledger.path)
    assert [row["outcome"] for row in reversed(summary)] == expected
    assert [path.read_bytes() for path in (store.path, ledger.path)] == before
    assert read_operational_summary(store.path, private_state / "missing.sqlite", limit=1)[0]["outcome"] == "UNCONFIRMED"
    store.record(CycleTelemetry(utc_timestamp(stamp), 1000, 2, 2, cold, "UNKNOWN", 0, 0, 0, "{}", None))
    assert read_operational_summary(store.path, ledger.path, limit=1)[0]["outcome"] == "AMBIGUOUS"


@pytest.mark.parametrize("field", (False, True))
@pytest.mark.parametrize(("extra", "status"), (
    ({}, 0),
    ({"multi_horizon_advisory_error": "FAILED"}, 1),
    ({"multi_horizon_delivery": [{"status": "SENT"}, {"status": "NOT_SENT"}]}, 1),
    ({"multi_horizon_delivery": [{"status": "ALREADY_SENT"}]}, 0),
    ({"multi_horizon_delivery": [{}]}, 1),
    ({"event_advisory_delivery": [{"delivery_status": "NOT_SENT"}]}, 1),
    ({"delivery": [{"state": "UNKNOWN_DELIVERY"}]}, 1),
))
def test_horizon_delivery_exit_code(monkeypatch, field, extra, status):
    result = {"scan": "PUBLISHED", "delivery": [], **extra}
    monkeypatch.setattr(radar, "run_field" if field else "run_recurrence", lambda **kwargs: result)
    args = (["--manual-v2-field"] if field else
            ["--expected-cadence", radar.CADENCE_V2, "--verify-systemd-timer", "--timer-unit", "fixture"])
    assert radar.main(args) == status


def test_private_read_projection_exact_recipient_separate_stores_and_stable_links(private_state):
    paths = {name: private_state / f"{name}.sqlite" for name in (
        "account_cache", "exchange_history", "manual_journal", "watchlist", "scorecard", "trade_memory",
    )}
    clock = Clock()
    approval = layer2.Layer2Approval(
        "a" * 64, NOW - 1, NOW + 20_000, TransportProfile("DIRECT", None), 12345,
        private_state / "unused-ca", "b" * 64, private_state / "unused-credential",
        (SYMBOL,), 10, allowed_routes=layer2.HISTORY_ROUTES,
    )
    policy = SimpleNamespace(require_approval=lambda _: approval)
    store = Layer2Store(paths["account_cache"])
    with store.connection(write=True) as db:
        store.start_capture(db, ACCOUNT_CAPTURE)
        context = AccountContextV1(ACCOUNT_SCHEMA, "FRESH", utc_timestamp(NOW), "2", "2", "1", "1", "9")
        snapshot = AccountSnapshot(context, (PositionExposureV1(SYMBOL, "2", "2"),))
        AccountContextCache.save(layer2.AccountCapture(approval, clock.sample(), "fixture", {}, db), snapshot)

    wire_rows = _wire_rows()
    fixture_history = SimpleNamespace(
        require_history_approval=lambda _: None,
        history_page=lambda page: wire_rows[page.route],
    )
    exchange = ExchangeHistoryStore(paths["exchange_history"])
    for route in layer2.HISTORY_ROUTES:
        result = exchange.sync(fixture_history, route, SYMBOL, start_ms=START, through_ms=THROUGH)
        assert result.status == "SYNC_COMPLETE"

    card = _triage_card(status="WATCH")
    watch = OpportunityWatchlist(paths["watchlist"])
    watch.transition(episode_id=card["episode_id"], symbol=SYMBOL, source_card_id=card["card_id"],
                     state="INTENDED_ACTION", actor_principal=ACTOR_REF, idempotency_key="track_p1", now_ms=NOW)
    journal = ManualTradeJournal(paths["manual_journal"])
    journal.record_event(trade_id="review_p1", event_kind="TRADE_OPEN", operator_id=ACTOR_REF,
                         operator_event_id="report_p1", symbol=SYMBOL, direction="LONG", reported_venue_ms=NOW,
                         linkage_type="NO_CARD_DISCRETIONARY", realized_pnl_usdt="99999",
                         note="This report is private.")
    score = ProspectiveScorecard(paths["scorecard"])
    signal = ProspectiveSignal.from_card(card, TICK)
    score.capture([signal])
    score.complete(signal.sample_id, CausalOutcome(
        "COMPLETED", utc_timestamp(NOW), "450", "-100", "75", "HYPOTHETICAL_CAUSAL_NET_OF_COST",
    ))
    memory = TradeMemory(paths["trade_memory"])
    memory.record(memory_id="process_p1", category="execution", lesson="Wait for confirmation", now_ms=NOW,
                  symbol=SYMBOL, linked_episode_id=card["episode_id"], linked_journal_id="review_p1")

    view = PrivateReadProjectionV1(authorized_recipient=ACTOR_REF, layer2_policy=policy, clock=clock,
                                   boot="fixture", **{f"{key}_path": value for key, value in paths.items()})
    query = dict(authenticated_recipient=ACTOR_REF, episode_id=card["episode_id"], symbol=SYMBOL,
                 journal_entry_id="review_p1", sample_id=signal.sample_id, through_ms=THROUGH, limit=1)
    before = {path: (path.stat().st_ino, path.stat().st_mode & 0o777, path.read_bytes()) for path in paths.values()}
    assert len({inode for inode, _, _ in before.values()}) == 6
    assert {mode for _, mode, _ in before.values()} == {0o600}
    with pytest.raises(BridgeError, match="PRIVATE_READ_RECIPIENT_UNAUTHORIZED"):
        view.read(**(query | {"authenticated_recipient": ACTOR_REF.upper()}))

    unlinked = view.read(**query)
    assert unlinked["account_cache"]["status"] == "FRESH"
    assert unlinked["account_cache"]["positions"][0]["symbol"] == SYMBOL
    assert unlinked["intended_action"] and unlinked["user_trades"] == () and unlinked["realized_pnl"] is None
    assert unlinked["journal_entry_ids"] == ("review_p1",)
    assert unlinked["watchlist"][0]["episode_id"] == card["episode_id"]
    assert unlinked["trade_memory"][0]["linked_journal_id"] == "review_p1"
    assert unlinked["hypothetical_mfe_mae_outcome"]["hypothetical_net_return_bps"] == "75"
    assert "99999" not in str(unlinked) and "This report is private." not in str(unlinked)

    linked = view.read(**query, trade_ids=(11,), order_ids=(51,), income_ids=(("FUNDING_FEE", 202),))
    assert linked["reconciliation_status"] == "RECONCILIATION_COMPLETE"
    assert linked["exchange_history_status"] == "EXCHANGE_HISTORY_AVAILABLE"
    assert set(linked["exchange_coverage_ms"]) == layer2.HISTORY_ROUTES
    assert [row["trade_id"] for row in linked["user_trades"]] == [11]
    assert linked["realized_pnl"] == {"USDT": "2.5"}
    clock.advance(10_000)
    stale = view.read(**query)["account_cache"]
    assert stale["reason"] == "LAYER2_SNAPSHOT_STALE" and stale["positions"] == ()
    assert {path: (path.stat().st_ino, path.stat().st_mode & 0o777, path.read_bytes())
            for path in paths.values()} == before
    paths["manual_journal"].chmod(0o640)
    with pytest.raises(SourceBlocked, match="REVIEW_STORE_PERMISSIONS"):
        view.read(**query)


def test_legacy_facades_keep_native_market_result_and_card_id(core_state):
    state, _, cards = core_state
    facade = AgentFacade(state)
    card_id = cards[0]["card_id"]
    legacy = facade.query("market_context", card_id=card_id)
    assert legacy["card_id"] == card_id
    report = Stage8Facade(state, facade=facade, clock_ms=lambda: TICK).market_context({"card_id": card_id})
    assert report["tool"] == "quant_market_context"
    assert report["deterministic_facts"] == {
        "items": [legacy], "canonical_reader": "quant_agent_bridge.context_reader",
    }
    assert report["provenance"]["market_lane"] == "SYNTHETIC"
    assert report["timestamps"]["query_wall_ms"] == TICK


def test_cycle_lineage_and_matched_shadow_export(private_state):
    runtime = StrategyRuntime(
        selection_manager=SelectionManager(),
        input_provider=FixtureInputProvider(lambda cycle, symbols: _make_generation_for_cycle(
            cycle_ms=cycle, symbols=symbols,
        )),
        shadow_root=_private_dir(private_state / "shadow"),
        legacy_state_dir=_private_dir(private_state / "legacy"),
    )
    result = runtime.run_cycle(TICK, now_utc=datetime.fromtimestamp(TICK / 1000, UTC), symbols=(SYMBOL,))
    path = Path(result.cycle_receipt_path)
    before = path.read_bytes()
    view = CycleLineageStatusV1.read(path, cycle_id=result.cycle_id).to_json_object()
    receipt = view["latest_receipt"]
    assert view["completed_cycle"] is True and view["s9_default"] == "DEFAULT_OFF"
    assert receipt["receipt_id"] == result.cycle_receipt_id
    assert receipt["generation_id"] == result.generation_id and receipt["default_b2_fallback"]
    assert receipt["production_card_ids"] == result.production_card_ids
    assert CycleLineageStatusV1.read(path, cycle_id="0" * 64).to_json_object()["completed_cycle"] is None
    assert path.read_bytes() == before

    path = private_state / "scorecard.sqlite"
    score = ProspectiveScorecard(path)
    created, expiry = utc_timestamp(TICK + 1), utc_timestamp(TICK + 900_000)
    b2 = ProspectiveSignal("b" * 64, SYMBOL, utc_timestamp(TICK), "c" * 64, PUBLICATION, STRATEGY,
                           "WATCH", "LONG", "100", "90", "110", "1", expiry, created, "DETERMINISTIC_WATCH")
    shadow = replace(b2, sample_id="d" * 64, source_card_id="e" * 64, strategy_id=SHADOW_STRATEGY_IDS[0],
                     target_price=None, fee_bps=None, eligibility_reason=SHADOW_SIGNAL_REASON)
    score.capture((b2, shadow, replace(shadow, sample_id="f" * 64, source_publication_sha256="9" * 64)))
    score.complete(b2.sample_id, CausalOutcome(
        "AMBIGUOUS", expiry, None, None, None, "AMBIGUOUS_CAUSAL_PATH",
    ))
    score.complete(shadow.sample_id, CausalOutcome(
        "COMPLETED", expiry, "450", "-100", None, "MFE_MAE_OBSERVATION",
    ))
    before = path.read_bytes()
    selection = dict(symbol=SYMBOL, tick_ms=TICK, source_publication_sha256=PUBLICATION)
    export = ProspectiveScorecard.read_matched_comparison(path, **selection)
    match, *others = export["comparisons"]
    assert match["match_status"] == "MATCHED"
    assert match["b2"]["outcome_status"] == "AMBIGUOUS"
    assert match["shadow"]["outcome_status"] == "COMPLETED"
    assert match["shadow"]["hypothetical_net_return_bps"] is None
    assert all(pair["match_status"] == "SHADOW_SAMPLE_UNAVAILABLE" for pair in others)
    assert export["observation_contract"]["persisted_bar_finality_and_availability"] == "UNAVAILABLE"
    assert path.read_bytes() == before
    score.capture((replace(shadow, sample_id="7" * 64),))
    assert ProspectiveScorecard.read_matched_comparison(path, **selection)["comparisons"][0][
        "match_status"
    ] == "AMBIGUOUS_SAMPLE_IDENTITY"
