"""Offline v1.3 takeover, reservation, authority, and packaging regressions."""

import json
from dataclasses import replace
from decimal import Decimal

import pytest

from quant_agent_bridge.advisory_policy import (
    AdvisoryEligibilityPolicyV1,
    AdvisoryMetadataV1,
    require_advisory_metadata_binding,
)
from quant_agent_bridge.event_advisory import FixtureAdvisoryV2Backend
from quant_agent_bridge.event_llm_gate import EventAdvisoryGate, EventAdvisoryPolicy
from quant_agent_bridge.facade import BridgeError
from quant_agent_bridge.feishu_card import render_card
from quant_core.account_context import AccountSnapshot
from quant_core.admission import CausalAdapter
from quant_core.cli import offline_scope
from quant_core.collector import ORIGIN_FIXTURE, collect
from quant_core.engine_v1 import Engine
from quant_core.event_bus import EventBus, EventBusPolicy
from quant_core.fixtures import FixtureClock
from quant_core.journal import Journal
from quant_core.model import DEFAULT_POLICY, encode
from quant_core.monitoring_contracts import AccountContextV1
from quant_core.opportunity_triage import OPPOSING_HORIZON_CONFLICT
from quant_core.portfolio_risk import ActiveAdvisoryReservationV1, reconcile_active_advisory_reservations
from quant_core.radar_runtime import assemble_contexts, radar_state_path
from quant_core.strategy_b2_adapter import LegacyB2Adapter, verify_b2_byte_parity
from quant_core.strategy_contracts import KNOWN_SYMBOLS, HorizonLane
from quant_core.strategy_runtime import (
    CausalAdapterInputProvider,
    SharedGenerationSnapshotAdapter,
    discover_multi_horizon,
)
from quant_research.multi_horizon_replay import MultiHorizonReplayEngine
from quant_research.simple_baseline import ZeroRReferenceStrategy
from quant_transport.budget import BudgetLedger

from test_runtime import pki  # noqa: F401
from test_v13_w1_engine_core import EXPECTED_WARMUP, TICK, _TrendTransport
from test_v13_w1_multi_horizon_replay import BASE_MS, DAY, SWING_MEDIUM, SimulationConfig, _build_5m_and_4h_tape
from test_v13_w1_risk_and_card import _order
from test_w2_g25_daily_use_ux import _document, host  # noqa: F401
from test_w2_g2_native_runtime_5sym import load_infra
from test_w2b1_triage_sizing_llm_guardian import _fresh_account, _orders, _pos


def _owner():
    return AdvisoryEligibilityPolicyV1.owner_personal_advisory_pilot(
        owner_authorization_ref="OWNER-FIXTURE-V13", policy_version="1.3",
    )


def test_v13_publication_to_bound_personal_advisory_and_offline_research(private_state, monkeypatch):
    state = private_state
    clock = FixtureClock(TICK + 20_000)
    wire = _TrendTransport(clock)
    budget = BudgetLedger(state / "market_evidence.sqlite", clock=clock, boot="unified-v13")
    publication = collect(budget, offline_scope("S3_PLAN_A", clock, KNOWN_SYMBOLS), wire, origin=ORIGIN_FIXTURE)
    now_ms = publication["as_of_ms"]
    assert (publication["attempts"], publication["total_weight"]) == (63, 93)
    assert publication["kline_warmup_bars"] == EXPECTED_WARMUP
    monkeypatch.setattr("quant_core.engine_v1.time.time_ns", lambda: now_ms * 1_000_000)
    adapter = CausalAdapter(budget.path)
    generation = CausalAdapterInputProvider(evidence_db=budget.path).acquire(cycle_ms=now_ms, symbols=KNOWN_SYMBOLS)
    assert all(
        {frame: len(rows) for frame, rows in snap.bars.items()} == EXPECTED_WARMUP
        and all(snap.legacy_market.bars[frame] == rows[-32:] for frame, rows in snap.bars.items())
        for snap in generation.symbols.values()
    )
    direct = Journal(state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    shared = Journal(state / "b2-parity.sqlite", create=True, policy=DEFAULT_POLICY)
    b2 = LegacyB2Adapter()
    controls = []
    for symbol in KNOWN_SYMBOLS:
        control = Engine(adapter, direct).evaluate(symbol, scan=publication["scan"])
        replay = b2.evaluate_legacy(
            symbol, adapter=SharedGenerationSnapshotAdapter(generation), journal=shared, scan=publication["scan"],
        )
        assert verify_b2_byte_parity(control, replay, ignore_recorded_wall_ms=False)["raw_byte_parity"]
        assert b2.replay_legacy_with_adapter(
            adapter, shared.path, card_id=replay["card_id"], symbol=symbol,
        )["status"] == "REPLAY_MATCH"
        controls.append(control)
    assembled = assemble_contexts(state, publication, controls, origin=ORIGIN_FIXTURE)
    assert all(row["cache"] == "INGESTED" for row in assembled), assembled

    discoveries = discover_multi_horizon(generation)
    assert len(discoveries) == 15
    assert {row.horizon_lane for row in discoveries} == set(HorizonLane)
    medium = next(row for row in discoveries if row.symbol == "BTCUSDT" and row.horizon_lane == HorizonLane.SWING_MEDIUM)
    intraday = next(row for row in discoveries if row.symbol == medium.symbol and row.horizon_lane == HorizonLane.INTRADAY)
    entry = intraday.reference_price
    # Extend the synthetic publication's real discovery output with an opposing scenario.
    opposing = replace(intraday, strategy_id="SWEEP_RECLAIM_SHADOW_V1", direction="SHORT",
                       invalidation_price=entry + Decimal("300"),
                       staged_targets=(entry - Decimal("1200"), entry - Decimal("1500")))
    horizon = load_infra(monkeypatch, "horizon_advisory")
    monkeypatch.setattr(horizon, "discover_multi_horizon", lambda actual: (*discover_multi_horizon(actual), opposing))
    cadence = load_infra(monkeypatch, "cadence_policy")
    root = radar_state_path(state)
    ledger = cadence.TickLedger(root / "recurrence.sqlite")
    risk = _fresh_account(available="10000", initial="0", now=now_ms)
    context = AccountContextV1(
        schema="QUANT_ACCOUNT_CONTEXT_V1", status="FRESH", as_of_utc=risk.captured_utc, gross_exposure_usdt=risk.gross_exposure_usdt,
        net_exposure_usdt=risk.net_exposure_usdt, effective_leverage=risk.effective_leverage,
        initial_margin_usdt=risk.initial_margin_usdt, available_margin_usdt=risk.available_margin_usdt,
    )
    account = AccountSnapshot(context, (), risk, (), _orders(now=now_ms))
    owner = _owner()
    args = dict(policy=owner, terms={symbol: (Decimal(3), Decimal("0.005")) for symbol in KNOWN_SYMBOLS},
                account=account, tick=TICK, now_ms=now_ms, max_events=5)
    source = publication | {"publication_sha256": generation.source_publication_sha256}
    result, cards, contexts, events = horizon.plan_horizon_advisories(state, root, ledger, controls, source, **args)
    assert result["selection"]["conflict_pairs"]
    assert len(events) >= 2, result["sizing_status"]
    assert any(OPPOSING_HORIZON_CONFLICT in item["advisory_metadata"].conflict_tags for item in contexts.values())
    assert all(item["advisory_metadata"].risk_profile == "CONSERVATIVE_PILOT" for item in contexts.values())
    account_risks = [Decimal(item["binding_sizing"].existing_portfolio_risk_usdt) for item in contexts.values()]
    assert account_risks[0] == 0 < account_risks[-1]
    with ledger.transaction() as db:
        previous = db.execute("SELECT COUNT(*) FROM horizon_advisory_reservations").fetchone()[0]
    _, _, _, next_events = horizon.plan_horizon_advisories(state, root, ledger, controls, source, **args)
    assert not {event.episode_id for event in events} & {event.episode_id for event in next_events}
    assert previous == len(events)

    target = next(event for event in events if contexts[event.source_card_id]["advisory_metadata"].conflict_tags)
    card, radar = cards[target.source_card_id]
    bound = contexts[target.source_card_id]
    bus = EventBus(root / "unified_advisory_test.sqlite", EventBusPolicy(enabled=True))
    bus.publish((target,), now_ms=now_ms)
    gate = EventAdvisoryGate(bus, EventAdvisoryPolicy(enabled=True, advisory_version="v2", max_input_tokens=16_384, max_output_tokens=2048),
                            FixtureAdvisoryV2Backend())
    outcome = gate.run_one_v2(clock_ms=lambda: now_ms, load_card=lambda _: (card, radar),
                              load_context=lambda *_: bound)
    assert outcome["card_a_delivery_ready"] and outcome["card_b"] is not None, outcome["reason"]
    assert outcome["routing_tier"] == "STRONG"
    for rendered in (outcome["card_a"], outcome["card_b"]):
        text = json.dumps(rendered, ensure_ascii=False)
        assert all(word in text for word in ("UNVALIDATED", "CONSERVATIVE_PILOT", OPPOSING_HORIZON_CONFLICT))

    # Research can model the discovered symbol and horizon from a separate synthetic tape.
    # Its diagnostic report carries no authority to change the advisory's status.
    tape = _build_5m_and_4h_tape(medium.symbol, start_ms=BASE_MS, end_ms=BASE_MS + DAY, warmup_4h=25)
    modeled = MultiHorizonReplayEngine(
        SimulationConfig(start_ms=BASE_MS, end_ms=BASE_MS + DAY, quantity=Decimal(1)),
    ).replay([tape], ZeroRReferenceStrategy, horizon_bucket=SWING_MEDIUM,
             enforce_horizon_bounds=False, allow_synthetic_unpartitioned=True)
    assert modeled.replay_fidelity == "BAR_MODELED_REPLAY"
    assert bound["advisory_metadata"].economic_status == "UNVALIDATED"


@pytest.mark.parametrize("shadow_case", ["empty", "nonempty", "scorer_failure"])
def test_h3_passive_runtime_reuses_one_publication_and_preserves_authority(private_state, monkeypatch, capsys, shadow_case):
    horizon = load_infra(monkeypatch, "horizon_advisory")
    cadence = load_infra(monkeypatch, "cadence_policy")
    clock = FixtureClock(TICK + 20_000)
    symbols = ("BTCUSDT",)
    budget = BudgetLedger(private_state / "market_evidence.sqlite", clock=clock, boot="h3-passive")
    publication = collect(budget, offline_scope("S3_PLAN_A", clock, symbols), _TrendTransport(clock), origin=ORIGIN_FIXTURE)
    now_ms = publication["as_of_ms"]
    monkeypatch.setattr("quant_core.engine_v1.time.time_ns", lambda: now_ms * 1_000_000)
    journal = Journal(private_state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    control = Engine(CausalAdapter(budget.path), journal).evaluate("BTCUSDT", scan=publication["scan"])
    controls = [control]
    control_bytes = encode(controls)
    assemble_contexts(private_state, publication, controls, origin=ORIGIN_FIXTURE)
    source = publication | {"publication_sha256": control["evaluation_receipt"]["source_publication_sha256"]}
    root = radar_state_path(private_state)

    acquired = []
    acquire = CausalAdapterInputProvider.acquire

    def counted(provider, **kwargs):
        generation = acquire(provider, **kwargs)
        acquired.append(generation)
        return generation

    monkeypatch.setattr(CausalAdapterInputProvider, "acquire", counted)
    if shadow_case == "empty":
        monkeypatch.setattr(horizon, "discover_multi_horizon", lambda generation: ())

    def plan(name):
        return horizon.plan_horizon_advisories(
            private_state, root, cadence.TickLedger(root / f"{name}.sqlite"), controls, source,
            policy=_owner(), terms={"BTCUSDT": (Decimal(3), Decimal("0.005"))},
            account=None, tick=TICK, now_ms=now_ms, max_events=5,
        )

    monkeypatch.delenv("QUANT_H3_PASSIVE_SHADOW", raising=False)
    with monkeypatch.context() as off:
        def unexpected_shadow(*args, **kwargs):
            pytest.fail("default-off runtime performed shadow work")
        off.setattr(horizon, "_observe_h3", unexpected_shadow)
        baseline = plan("baseline")
    assert len(acquired) == 1 and capsys.readouterr().err == ""

    monkeypatch.setenv("QUANT_H3_PASSIVE_SHADOW", "1")
    if shadow_case == "scorer_failure":
        def failed_scorer(*args, **kwargs):
            raise RuntimeError("fixture sensitive detail")
        monkeypatch.setattr(horizon, "score_opportunities_v2", failed_scorer)
    observed = plan("observed")
    assert observed == baseline
    assert encode(controls) == control_bytes
    assert len(acquired) == 2 and acquired[0].generation_id == acquired[1].generation_id

    regime, batch = map(json.loads, capsys.readouterr().err.splitlines())
    assert regime["schema_version"] == "QUANT_REGIME_V3_SHADOW_TELEMETRY_V1"
    assert regime["symbol"] == "BTCUSDT"
    v2 = baseline[0]["horizon_assessment"]["by_symbol"]["BTCUSDT"]["router_state"]
    assert regime["v2"]["eligible_strategy_ids"] == v2["eligible_strategy_ids"]
    assert regime["v2"]["direction"] == v2["direction"]
    if shadow_case == "scorer_failure":
        assert batch == {"h3_shadow_error": "SCORING_BATCH", "error_type": "RuntimeError"}
    else:
        assert batch["schema_version"] == "QUANT_OPPORTUNITY_SCORE_BATCH_V2"
        assert batch["fixed_r_authority_preserved"] is True
        assert bool(batch["results"]) is (shadow_case == "nonempty")
        assert {result["candidate_id"] for result in batch["results"]} == set(baseline[1])
        assert all(result["strategy_id"] != "B2_TREND_SETUP_V1" for result in batch["results"])


def test_t2_f01_r2_unrelated_one_usdt_position_cannot_release_50_usdt_risk_and_490_usdt_notional():
    reservation = ActiveAdvisoryReservationV1(
        reservation_id="example", candidate_id="example", symbol="BTCUSDT", direction="LONG",
        reserved_risk_usdt="50", reserved_notional_usdt="490", reserved_margin_usdt="98",
        created_ms=TICK, expires_ms=TICK + 60_000,
    )
    tiny = _pos("BTCUSDT", "0.01", "100", "100", "1", side="LONG")
    order = _order(order_id="fixture-order", orig_qty="4.9")
    orders = _orders(order, now=TICK + 1000)
    assert reconcile_active_advisory_reservations(
        (reservation,), now_ms=TICK + 1000, positions=(tiny,), open_orders=orders,
    ) == (reservation,)
    attributed = replace(reservation, reconciled_order_id=order.order_id)
    assert reconcile_active_advisory_reservations(
        (attributed,), now_ms=TICK + 1000, open_orders=orders,
    )[0].status == "RECONCILED_FILLED"


@pytest.mark.parametrize("change", [{"economic_status": "ECONOMICALLY_QUALIFIED"}, {"conditional_stop": "99999"}])
def test_t2_f03_r2_tampered_metadata_is_rejected(change):
    from test_w2_fix_b1_integration import _candidate

    card, context = _candidate(symbol="BTCUSDT")
    owner = _owner()
    card.update(strategy="SWEEP_RECLAIM_SHADOW_V1", strategy_id="SWEEP_RECLAIM_SHADOW_V1",
                strategy_version="1", horizon_lane="INTRADAY")
    decision = owner.evaluate(owner.qualification_for(card["strategy_id"], "1"),
                              legacy_market_status=card["market_status"], card=card)
    metadata = AdvisoryMetadataV1.from_decision(decision, authoritative_policy=owner, card=card)
    require_advisory_metadata_binding(metadata, card=card, authoritative_policy=owner)
    with pytest.raises(ValueError, match="ADVISORY_METADATA_BINDING_MISMATCH"):
        AdvisoryMetadataV1.from_decision(
            replace(decision, owner_authorization_ref="OWNER-UNVERIFIED-SOL"),
            authoritative_policy=owner, card=card,
        )
    changed = replace(metadata, **change)
    with pytest.raises(ValueError, match="ADVISORY_METADATA_BINDING_MISMATCH"):
        require_advisory_metadata_binding(changed, card=card, authoritative_policy=owner)
    with pytest.raises(BridgeError, match="ADVISORY_METADATA_BINDING_MISMATCH"):
        render_card(card, market_context=context, advisory_metadata=changed)
    with pytest.raises(ValueError, match="ADVISORY_METADATA_BINDING_MISMATCH"):
        require_advisory_metadata_binding(
            replace(changed, binding_sha256=changed.content_sha256()), card=card, authoritative_policy=owner,
        )


def test_v13_bootstrap_keeps_default_off_and_installs_explicit_owner_policy(host, tmp_path, monkeypatch):
    bootstrap, args, _, operator, _, _ = host
    assert bootstrap.main(args) == 0
    market = operator / "config.json"
    assert "owner_advisory" not in json.loads(market.read_bytes())
    source = tmp_path / "owner-advisory.json"
    eligibility = {"allow_unvalidated_personal_advisory": True,
                   "owner_authorization_ref": "OWNER-FIXTURE-V13", "policy_version": "1.3"}
    _document(source, {"eligibility": eligibility, "instrument_terms": {
        "BTCUSDT": {"leverage": "3", "maintenance_margin_rate": "0.005"},
    }})
    assert bootstrap.main([*args, "--owner-advisory-policy", str(source)]) == 0
    written = json.loads(market.read_bytes())
    assert written["owner_advisory"]["eligibility"] == eligibility
    assert written["event_advisory"]["enabled"] is True
    preflight = load_infra(monkeypatch, "preflight_radar")
    result = preflight._check_personal_config(operator, "S3_PLAN_A", expected_uid=0)
    assert result["status"] == "PASS", result["errors"]
    assert (result["planned_requests"], result["planned_weight"]) == (63, 93)
    assert not (operator / "s9-activation.json").exists()
