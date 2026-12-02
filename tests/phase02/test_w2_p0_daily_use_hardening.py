"""Offline P0 daily-use regression tests."""

from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
from subprocess import CompletedProcess
from threading import Event
from types import SimpleNamespace

import pytest

from quant_agent_bridge.event_advisory import (
    DELIVERY_LABEL_FALLBACK,
    EvidenceReferenceV2,
    FixtureAdvisoryV2Backend,
    validate_event_advisory_v2,
)
from quant_agent_bridge.event_llm_gate import EventAdvisoryGate
from quant_agent_bridge.facade import AgentFacade, BridgeError
from quant_agent_bridge.feishu_card import render_card, with_review_buttons
from quant_agent_bridge.feishu_interaction import FeishuInteraction
from quant_agent_bridge.feishu_sender import FeishuSender
from quant_agent_bridge.hermes_adapter import HOME_CHAT, FeishuOrigin
from quant_agent_bridge.manual_journal import ManualTradeJournal
from quant_agent_bridge.opportunity_watchlist import INTENTION_NOTICE, OpportunityWatchlist
from quant_agent_bridge.outbox import DeliveryKey, Outbox
from quant_agent_bridge.review_reconciliation import FillReferenceV1, ReviewWindowSummaryV1, ReviewWindowScopeV1, review_window
from quant_agent_bridge.trade_memory import TradeMemory
from quant_core.exchange_history import ExchangeHistoryStore
from quant_core.model import digest
from quant_core.monitoring_contracts import utc_timestamp
from quant_core.prospective_scorecard import CausalOutcome, ProspectiveScorecard, ProspectiveSignal
from quant_transport import layer2

from test_w2_fix_b1_integration import NOW, POLICY, TICK, _assessment, _candidate, _publish
from test_w2b2_daily_use_mvp import START, SYMBOL, _wire_rows

SENDER = "ou_paired_test"
OTHER = "ou_other_test"
SIGNING_KEY = b"synthetic-callback-test-key-only!"


@pytest.mark.parametrize("case", ["verified", "unknown", "input", "output", "timeout", "uid", "canary", "binding"])
def test_v2_provider_usage_and_evidence(private_state, case):
    card, context = _candidate()
    bus, event = _publish(private_state, "p0-advisory", card, context)
    release = Event()

    class Backend(FixtureAdvisoryV2Backend):
        def generate(self, prompt, **limits):
            assert b"fixture-private-canary" not in prompt and b"liquidity" in prompt
            assert limits["max_input_tokens"] == POLICY.max_input_tokens
            if case == "timeout":
                release.wait(timeout=2)
            reply = super().generate(prompt, **limits)
            body = json.loads(reply.output)
            body["grounded_thesis"] = "Market liquidity remains uncertain."
            if case == "uid":
                body["grounded_thesis"] += " ＵＩＤ is private."
            if case == "canary":
                body["grounded_thesis"] += " fixture-private-canary."
            if case == "binding":
                body["evidence_refs"][0]["source_id"] = "b" * 64
            return replace(
                reply, output=json.dumps(body).encode(),
                input_tokens=None if case == "unknown" else limits["max_input_tokens"] + 1 if case == "input" else 382,
                output_tokens=None if case == "unknown" else limits["max_output_tokens"] + 1 if case == "output" else 94,
            )

    policy = replace(POLICY, daily_call_cap=1, timeout_ms=25 if case == "timeout" else 5000)
    gate = EventAdvisoryGate(bus, policy, Backend())
    try:
        outcome = gate.run_one_v2(
            clock_ms=lambda: NOW, load_card=lambda _: (card, context),
            load_context=lambda *_: _assessment(card, context) | {"journal_notes": ["Review liquidity and fixture-private-canary."]},
        )
    finally:
        release.set()
    usage = outcome["provider_usage"]
    assert usage["calls"] == 1 and isinstance(usage["wall_ms"], int)
    if case in ("verified", "unknown"):
        verified = validate_event_advisory_v2(outcome["advisory"])
        assert "liquidity" in verified.grounded_thesis
        assert verified.evidence_refs == (EvidenceReferenceV2("CANDIDATE_EVENT", event.event_id),)
        assert outcome["card_b"] is not None
        assert usage["input_tokens"] == ("UNKNOWN" if case == "unknown" else 382)
        assert usage["output_tokens"] == ("UNKNOWN" if case == "unknown" else 94)
    else:
        assert outcome["reason"] == {
            "input": "PROVIDER_TOKEN_BUDGET", "output": "PROVIDER_TOKEN_BUDGET", "timeout": "BACKEND_TIMEOUT",
            "uid": "VERIFIER_REJECTED", "canary": "VERIFIER_REJECTED", "binding": "VERIFIER_REJECTED",
        }[case]
        assert outcome["delivery_label"] == DELIVERY_LABEL_FALLBACK
        assert outcome["card_a"] and outcome["card_b"] is None
        assert "fixture-private-canary" not in json.dumps(outcome)
        if case == "timeout":
            assert usage["wall_ms"] >= policy.timeout_ms and usage["output_tokens"] == "UNKNOWN"

    if case == "verified":
        other, other_context = _candidate(symbol="ETHUSDT", scan=2)
        _, other_event = _publish(private_state, "p0-advisory-other", other, other_context)
        bus.publish([other_event], now_ms=NOW)
        denied = gate.run_one_v2(
            clock_ms=lambda: NOW, load_card=lambda _: (other, other_context),
            load_context=lambda *_: _assessment(other, other_context),
        )
        assert denied["reason"] == "DAILY_CAP"
        assert denied["provider_usage"]["calls"] == 0 and denied["card_b"] is None


@pytest.fixture
def interaction(private_state):
    policy = private_state / "synthetic-approved.json"
    policy.write_text(json.dumps({SENDER: {}, OTHER: {}}))
    policy.chmod(0o600)
    return FeishuInteraction(
        policy=policy, facade=AgentFacade(private_state),
        watchlist=OpportunityWatchlist(private_state / "watchlist.sqlite"),
        journal=ManualTradeJournal(private_state), memory=TradeMemory(private_state / "memory.sqlite"),
        market_context=lambda **_: {},
    )


def _origin(message, stamp, sender=SENDER):
    return FeishuOrigin(sender, HOME_CHAT, "om_" + message, stamp)


def _command(handler, request, origin):
    return handler.handle(origin, request, human_text="QUANT " + json.dumps(request))


def test_callback_and_text_share_replay_ordering(interaction, write_card):
    episode = {"episode_id": digest(["p0-episode"]), "group_id": digest(["p0-group"]),
               "symbol": SYMBOL, "expires_at_ms": NOW + 60_000}
    card = write_card(episode=episode, stamp=NOW - 1000)
    rendered = with_review_buttons(render_card(card), card, chat_id=HOME_CHAT,
                                   sender_open_id=SENDER, signing_key=SIGNING_KEY)
    assert not any(private in json.dumps(rendered) for private in (HOME_CHAT, SENDER, SIGNING_KEY.decode()))
    actions = {button["value"]["action"]: button["value"] for button in rendered["elements"][-1]["actions"]}

    def callback(action, stamp, sender=SENDER):
        return interaction.handle_callback(_origin("card", stamp, sender), actions[action], signing_key=SIGNING_KEY)

    assert callback("details", NOW)["source_refs"]["source_card_id"] == card["card_id"]
    with pytest.raises(BridgeError, match="REVIEW_CALLBACK_AUDIENCE_INVALID"):
        callback("track", NOW, OTHER)
    with pytest.raises(BridgeError, match="REVIEW_CALLBACK_AUDIENCE_INVALID"):
        interaction.handle_callback(_origin("card", NOW), actions["track"] | {"action": "skip"}, signing_key=SIGNING_KEY)
    first = callback("track", NOW)
    selection = {"episode_id": episode["episode_id"]}
    _command(interaction, {"action": "track", **selection}, _origin("track_again", NOW + 5))
    with pytest.raises(BridgeError, match="WATCHLIST_TRANSITION_STALE"):
        callback("skip", NOW + 4)
    intended = _command(interaction, {"action": "intended_action", **selection}, _origin("intent", NOW + 8))
    assert intended["data"]["notice"] == INTENTION_NOTICE
    assert callback("track", NOW) == first
    assert interaction.watchlist.history(episode["episode_id"])[-1].state == "INTENDED_ACTION"
    with pytest.raises(BridgeError, match="REVIEW_ACTION_IDENTITY_MISMATCH"):
        _command(interaction, {"action": "intended_action", **selection}, _origin("intent", NOW + 8, OTHER))
    with pytest.raises(BridgeError, match="REVIEW_CALLBACK_CARD_INVALID"):
        callback("skip", episode["expires_at_ms"])


def test_ambiguous_outbox_has_no_second_post(private_state, monkeypatch):
    from quant_agent_bridge import feishu_sender

    sends = []

    def post(_host, _port, _context, path, body, **_):
        if path == feishu_sender.TOKEN_PATH:
            return 200, {"code": 0, "tenant_access_token": "synthetic-access"}
        sends.append(body)
        return None, {}

    monkeypatch.setattr(feishu_sender, "post_json", post)
    config = SimpleNamespace(base_url="https://127.0.0.1", app_id="synthetic", app_secret="synthetic-app-secret",
                             receive_id_type="chat_id", receive_id=HOME_CHAT)
    outbox = Outbox(private_state)
    key = DeliveryKey("card", HOME_CHAT, digest(["card"]))
    receipt = FeishuSender._send_rendered(outbox, key, config, {}, lambda: None)
    assert receipt["delivery_status"] == "NOT_SENT" and receipt["confirmation_status"] == "AMBIGUOUS"
    assert FeishuSender._send_rendered(Outbox(private_state), key, config, {}, lambda: None) == receipt
    assert len(sends) == 1
    assert outbox.acknowledge_reconciled(key, "om_verified")["status"] == "SENT"
    assert FeishuSender._send_rendered(outbox, key, config, {}, lambda: None)["status"] == "ALREADY_SENT"
    assert len(sends) == 1


def test_manual_lifecycle_and_window_attribution(private_state, interaction):
    journal = interaction.journal
    base = {"action": "manual_journal", "journal_entry_id": "p0_trade", "symbol": SYMBOL, "direction": "LONG"}

    def record(kind, suffix, time_ms, *, sender=SENDER, values=None, note=""):
        request = base | {"event_kind": kind, "note": note}
        if values is not None:
            request["values"] = values
        return _command(interaction, request, _origin(suffix, time_ms, sender))

    assert record("TRADE_OPEN", "open", START, values={"entry_price": "97"})["data"]["exchange_fill_status"] == "UNVERIFIED"
    with pytest.raises(BridgeError, match="MANUAL_JOURNAL_PRINCIPAL_MISMATCH"):
        record("TRADE_CLOSE", "bad_close", START + 3, sender=OTHER)
    record("TRADE_AMEND", "amend", START + 1, values={"planned_stop_price": "95"})
    record("TRADE_ADD", "add", START + 2, values={"quantity_base": "2"})
    record("TRADE_PARTIAL_CLOSE", "partial", START + 3, values={"quantity_base": "1"})
    close = {"exit_price": "110", "realized_pnl_usdt": "99999"}
    closed = record("TRADE_CLOSE", "close", START + 4, values=close)
    assert record("TRADE_CLOSE", "close", START + 4, values=close) == closed
    with pytest.raises(BridgeError, match="MANUAL_JOURNAL_ALREADY_CLOSED"):
        record("TRADE_ADD", "late_add", START + 5, values={"quantity_base": "1"})
    record("TRADE_NOTE", "note", START + 5, note="Closed after review.")
    trade = journal.query(kind="trade_detail", trade_id="p0_trade")["trades"][0]
    assert trade["lifecycle_state"] == "CLOSED" and trade["event_count"] == 6

    scorecard = ProspectiveScorecard(private_state / "scorecard.sqlite")
    candidate, _ = _candidate()
    signal = ProspectiveSignal.from_card(candidate, TICK)
    scorecard.capture([signal])
    scorecard.complete(signal.sample_id, CausalOutcome("COMPLETED", utc_timestamp(NOW), "450", "-100", "75",
                                                       "HYPOTHETICAL_CAUSAL_NET_OF_COST"))
    asset_rows = _wire_rows()
    asset_rows[layer2.USER_TRADES].append(asset_rows[layer2.USER_TRADES][0] | {
        "id": 21, "orderId": 91, "time": NOW - 2 * 86_400_000, "realizedPnl": "7",
    })

    def history_page(query):
        return [row for row in asset_rows[query.route] if query.start_ms <= row["time"] <= query.end_ms]

    transport = SimpleNamespace(history_scope=lambda _: layer2.HISTORY_ROUTES,
                                require_history_approval=lambda _: None, history_page=history_page)
    exchange = ExchangeHistoryStore(private_state / "exchange.sqlite")
    end = NOW + 1
    for route in layer2.HISTORY_ROUTES:
        result = exchange.sync(transport, route, SYMBOL, start_ms=end - 7 * 86_400_000, through_ms=end - 1)
        assert result.status == "SYNC_COMPLETE"
    reference = FillReferenceV1(11, "101", START - 1000, digest(["independent reference"]))
    future_reference = FillReferenceV1(12, "101", START + 50, digest(["future reference"]))
    scope = ReviewWindowScopeV1(
        SYMBOL, trade_ids=(11, 12, 21), order_ids=(51,), income_ids=(("FUNDING_FEE", 202),),
        sample_ids=(signal.sample_id,), fill_references=(reference, future_reference),
    )
    args = dict(end_ms=end, scopes=(scope,), journal=journal, exchange=exchange, scorecard_path=scorecard.path)
    daily = review_window(window="DAILY", transport=transport, **args)
    weekly = review_window(window="WEEKLY", transport=transport, **args)
    assert isinstance(daily, ReviewWindowSummaryV1)
    assert daily.exchange_history_status == weekly.exchange_history_status == "EXCHANGE_HISTORY_AVAILABLE"
    assert daily.realized_pnl == {"USDT": "5.0"} and weekly.realized_pnl == {"USDT": "12.0"}
    assert daily.fees == {"USDT": "0.2"} and daily.funding == {"USDT": "-0.02"}
    assert daily.slippage_bps == {"BTCUSDT:11": "99.0099", "BTCUSDT:12": "UNKNOWN"}
    assert daily.slippage_references == {"BTCUSDT:11": reference}
    assert daily.manual_journal_events[-2]["realized_pnl_usdt"] == "99999"
    assert daily.hypothetical_scorecard[0]["hypothetical_net_return_bps"] == "75"
    denied = review_window(window="DAILY", **args)
    assert denied.exchange_history_status == "EXCHANGE_HISTORY_UNAVAILABLE" and denied.realized_pnl is None
    missing = replace(scope, trade_ids=(*scope.trade_ids, 99))
    partial = review_window(window="DAILY", transport=transport, **(args | {"scopes": (missing,)}))
    assert partial.exchange_history_status == "RECONCILIATION_PARTIAL"


def test_v2_preflight_aligns_timer_release_and_activation(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[2] / "infrastructure/s6-radar/preflight_radar.py"
    spec = importlib.util.spec_from_file_location("p0_preflight_radar", path)
    preflight = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(preflight)
    radar = preflight.run_radar
    scripts = Path(preflight.__file__).parent
    timer = tmp_path / "quant-s6-radar.timer"
    timer.write_bytes((scripts / "quant-s6-radar.timer.in").read_bytes())
    manifest = tmp_path / "RELEASE_MANIFEST.json"
    manifest.write_text('{"schema":"QUANT_S5_UNIFIED_RELEASE_V1"}')
    approval = tmp_path / "owner-recurrence-v2.json"
    approval.write_text(json.dumps({
        "schema": radar.RECURRING_SCHEMA, "cadence": radar.CADENCE_V2,
        "approved_destination": HOME_CHAT, "valid_from_utc": "2025-01-01T00:00:00Z",
        "valid_until_utc": "2027-01-01T00:00:00Z", "revoked": False, "config_sha256": "a" * 64,
        "policy": radar.load_sibling("cadence_policy").POLICY, "normal_minutes": 15, "active_minutes": 5,
        "summary_hours": 4, "daily_limits": {"cycles": 1, "requests": 100, "weight": 100},
        "release_manifest_sha256": sha256(manifest.read_bytes()).hexdigest(), "feishu_config_sha256": "b" * 64,
    }))
    for name in ("_check_personal_config", "_check_budget_and_headroom", "_check_layer1_scope"):
        monkeypatch.setattr(preflight, name, lambda *_, **__: {"status": "PASS"})
    monkeypatch.setattr(preflight.run_radar, "compute_config_sha256", lambda *_, **__: "a" * 64)
    monkeypatch.setattr(preflight.run_radar, "verify_loaded_systemd_timer", lambda *_, **__: radar.CADENCE_V2)
    versions = []

    def check_versions(_venv, version, **_):
        versions.append(version)
        return {"status": "PASS"}

    monkeypatch.setattr(preflight, "_check_cli_versions", check_versions)
    calls = []

    def runner(args):
        calls.append(args)
        assert args[-2] == str(manifest)
        return CompletedProcess(args, 0, "", "")

    options = dict(state_dir=tmp_path, venv_dir=tmp_path, approval_path=approval,
                   expected_cadence=radar.CADENCE_V2, timer_unit_path=timer, boot="offline", runner=runner,
                   now=datetime(2026, 12, 2, tzinfo=UTC))
    offline = preflight.run_preflight(**options)
    assert offline["ok"] and offline["execution_mode"] == "OFFLINE_TIMER_FILE"
    assert offline["release_label"] == "V1_2_DEVELOPMENT" and versions == ["1.1.0.dev0"]
    assert offline["activation_matrix"]["controller_review"] == "REQUIRED"
    assert offline["activation_matrix"]["market_recurrence"] == "PENDING"
    required = preflight.run_preflight(**options, require_approval=True)
    assert not required["ok"]
    installed = preflight.run_preflight(**options, require_approval=True, verify_systemd_timer=True)
    assert installed["ok"] and installed["activation_matrix"]["market_recurrence"] == "OFFLINE_CHECKS_PASSED"
    assert len(calls) == 2
    manifest.write_text("{}")
    drifted = preflight.run_preflight(**options, require_approval=True, verify_systemd_timer=True)
    assert not drifted["ok"] and "manifest pin mismatch" in drifted["checks"]["owner_approval"]["errors"][0]
    wrong_timer = preflight.run_preflight(**(options | {"expected_cadence": "4h"}))
    assert wrong_timer["checks"]["owner_approval"]["state"] == "CADENCE_MISMATCH"
    assert "WantedBy=timers.target" in timer.read_text()
    assert "--expected-cadence 15m-5m" in (scripts / "quant-s6-radar.service.in").read_text()
