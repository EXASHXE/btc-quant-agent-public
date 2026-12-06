"""Offline workspace recovery, provider budgets and original-message delivery."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace

import pytest
from test_v15_client05_sol import _bind, _buttons, _export, _qualified_candidate, _text
from test_w2_fix_b1_integration import NOW, TICK
from test_w2_p0_daily_use_hardening import SENDER, SIGNING_KEY, interaction  # noqa: F401

from quant_agent_bridge.ai_workspace import APP_ID, LEGACY_SCHEMA, ReviewBinding, ReviewLedger
from quant_agent_bridge.client05_interaction import Client05Interaction
from quant_agent_bridge.event_advisory import BackendReply, FixtureAdvisoryV2Backend
from quant_agent_bridge.event_llm_gate import EventAdvisoryPolicy
from quant_agent_bridge.hermes_adapter import HOME_CHAT, FeishuOrigin
from quant_agent_bridge.outbox import CardUpdateKey, CardUpdateOutbox
from quant_core.opportunity_triage import TriageCandidate, triage_opportunities
from quant_core.review_storage import review_db

ORIGINAL = "om_client07_mock"
BASE_REVISION = 1


@pytest.fixture
def workspace(private_state, interaction):  # noqa: F811
    card, context = _qualified_candidate()
    cards = [card]
    interaction.facade = SimpleNamespace(
        state=private_state, latest_cards=lambda symbol=None: [row for row in cards if symbol in (None, row["symbol"])],
        card_detail=lambda card_id: card, episode_history=lambda episode_id, *, limit: [card],
    )
    interaction.market_context = lambda card_id: context
    assessment, = triage_opportunities((TriageCandidate(card, context),), tick_ms=TICK, now_ms=NOW)
    assert assessment.admitted
    interaction.watchlist.retain_details(card, assessment=assessment)
    outbox = CardUpdateOutbox(private_state)
    anchor = CardUpdateKey(
        ORIGINAL, HOME_CHAT, card["episode_id"], card.get("opportunity_id") or card["card_id"],
        card["evaluation_receipt"]["source_publication_sha256"], BASE_REVISION, "EXECUTABLE", "a" * 64,
    )
    outbox.record_initial_delivery(anchor)
    now = [NOW]
    config = private_state / "mock-feishu.json"
    raw = json.dumps({"app_id": "fixture-app", "app_secret": "fixture-secret", "receive_id": HOME_CHAT,
                      "receive_id_type": "chat_id", "native_radar_cards": True}).encode()
    config.write_bytes(raw)
    config.chmod(0o600)
    calls = []

    def make(*, transport=None, hook=None, cap=None):
        def generate(prompt, **kwargs):
            calls.append((json.loads(prompt)["routing_tier"], kwargs["model_requested"]))
            if hook is not None:
                hook()
            reply = FixtureAdvisoryV2Backend().generate(prompt, **kwargs)
            return replace(reply, output_tokens_scope="HERMES_SESSION",
                           output_tokens=1400, visible_output_tokens=300, reasoning_tokens=1100, total_tokens=1923)

        return Client05Interaction(
            interaction, clock_ms=lambda: now[0], ledger=private_state / "reviews.sqlite",
            policy=EventAdvisoryPolicy(enabled=True, advisory_version="v2", max_hermes_session_tokens=cap),
            candidate_backend=SimpleNamespace(generate=generate), authorized=lambda: True,
            enable_workspace=True, update_transport=transport, update_config_path=config,
            update_config_sha256=sha256(raw).hexdigest(),
        )

    origin = FeishuOrigin(SENDER, HOME_CHAT, ORIGINAL, NOW)
    value = _bind("candidate", card["card_id"], card["symbol"])("fast")
    binding = ReviewBinding(origin, value, None, NOW + 10_000)
    return SimpleNamespace(make=make, origin=origin, value=value, key=binding.request_id, now=now, calls=calls,
                           card=card, anchor=anchor, outbox=outbox, cards=cards)


def click(client, workspace):
    return client.handle(workspace.origin, workspace.value, signing_key=SIGNING_KEY)


def test_restart_duplicate_click_and_bound_card_ack(workspace):
    updates = []

    def patch(message, card, key, config):
        assert key.original_message_id == message == ORIGINAL
        assert key.receive_id == config.receive_id == HOME_CHAT
        assert {value["revision"] for value in _buttons(card).values()} == {2}
        updates.append(card)
        return 200, {"code": 0}

    first = workspace.make(transport=patch, cap=1923)
    queued = click(first, workspace)
    assert "排队中" in _text(queued["card"]["data"])
    assert click(first, workspace) == queued
    assert first.workspace.outcome(workspace.key)["invocation"] == "NOT_STARTED"
    resumed = workspace.make(transport=patch, cap=1923)
    with ThreadPoolExecutor(2) as workers:
        list(workers.map(lambda client: client.tick(signing_key=SIGNING_KEY), (first, resumed)))
    assert workspace.calls == [("FAST", "fixture-v1")]
    assert len(updates) == 1 and "已完成 · 已核验" in _text(updates[0])
    assert first.workspace.outcome(workspace.key)["delivery"] == "UPDATED"
    assert first.workspace.outcome(workspace.key)["metrics"]["total_tokens"] == 1923
    assert click(resumed, workspace)["toast"]["type"] == "info"
    for verb in ("fast", "track"):
        revised = _buttons(updates[0])[verb]
        response = resumed.handle(workspace.origin, revised, signing_key=SIGNING_KEY)["card"]["data"]
        assert "已完成 · 已核验" in _text(response)
        assert len(workspace.calls) == 1
    _export("client07_workspace_flow.json", {"queued": queued["card"]["data"], "updated": updates[0]})


def test_ambiguous_delivery_and_reconcile(workspace):
    updates = []

    def patch(message, card, key, config):
        updates.append(key)
        raise TimeoutError

    client = workspace.make(transport=patch)
    click(client, workspace)
    client.tick(signing_key=SIGNING_KEY)
    restarted = workspace.make(transport=patch)
    restarted.tick(signing_key=SIGNING_KEY)
    assert len(updates) == 1 and len(workspace.calls) == 1
    assert click(restarted, workspace)["toast"]["type"] == "info"
    assert restarted.workspace.outcome(workspace.key)["delivery"] == "AMBIGUOUS"
    restarted.reconcile_update(updates[0], independently_confirmed=True)
    assert restarted.workspace.outcome(workspace.key)["delivery"] == "UPDATED"


def test_fallback_is_verified_only_for_original(workspace):
    client = workspace.make()
    click(client, workspace)
    client.tick(signing_key=SIGNING_KEY)
    result = click(client, workspace)["card"]["data"]
    assert "已完成 · 已核验" in _text(result)
    other = replace(workspace.origin, message_id="om_wrong_fixture")
    assert "card" not in client.handle(other, workspace.value, signing_key=SIGNING_KEY)
    assert len(workspace.calls) == 1
    assert client.workspace.outcome(workspace.key)["delivery"] == "FALLBACK"
    _export("client07_workspace_fallback.json", {"verified_fallback": result})


@pytest.mark.parametrize("failure", ["expired", "changed", "budget", "backend", "lost"])
def test_failures_are_terminal_without_provider_retry(workspace, failure):
    def hook():
        if failure == "changed":
            workspace.cards.clear()
        elif failure == "backend":
            raise RuntimeError("fixture sensitive provider error")
        elif failure == "lost":
            raise SystemExit(12)

    client = workspace.make(hook=hook, cap=1800 if failure == "budget" else None)
    click(client, workspace)
    if failure == "expired":
        workspace.now[0] += 301_000
    if failure == "lost":
        with pytest.raises(SystemExit):
            client.tick(signing_key=SIGNING_KEY)
        assert client.workspace.outcome(workspace.key)["state"] == "RUNNING"
        workspace.now[0] += 5_001
    restarted = workspace.make(hook=hook)
    if failure != "lost":
        client.tick(signing_key=SIGNING_KEY)
    restarted.tick(signing_key=SIGNING_KEY)
    outcome = restarted.workspace.outcome(workspace.key)
    assert outcome["state"] == {"expired": "EXPIRED", "changed": "STALE"}.get(failure, "FAILED")
    assert outcome["reason"] == {
        "expired": "REQUEST_EXPIRED", "changed": "BINDING_CHANGED", "budget": "HERMES_SESSION_TOKEN_BUDGET",
        "backend": "BACKEND_ERROR", "lost": "RESPONSE_LOST",
    }[failure]
    assert outcome["invocation"] == {"expired": "NOT_STARTED", "changed": "RETURNED",
                                     "budget": "RETURNED"}.get(failure, "UNKNOWN")
    assert outcome["delivery"] == "NOT_ATTEMPTED"
    assert len(workspace.calls) == (0 if failure == "expired" else 1)


def test_legacy_reservation_survives_additive_migration(private_state, workspace):
    path = private_state / "legacy-reviews.sqlite"
    with review_db(path, APP_ID, schema=LEGACY_SCHEMA) as db:
        db.execute("INSERT INTO reviews VALUES (?, ?, ?, 'PENDING', NULL)",
                   (workspace.value["action_id"], NOW, NOW + 5_000))
    ledger = ReviewLedger(path, lambda: NOW, EventAdvisoryPolicy())
    binding = ReviewBinding(workspace.origin, workspace.value, None, NOW + 10_000)
    assert ledger.request(binding, workspace.value["action_id"], input_digest="b" * 64, may_enqueue=True) == ("LEGACY", None)
    assert ledger.next_job() is None
    with review_db(path, APP_ID, schema=LEGACY_SCHEMA) as db:
        assert db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 1


@pytest.mark.parametrize(("scope", "total", "visible", "reason"), [
    ("HERMES_SESSION", 1500, 499, None),
    ("HERMES_SESSION", 1501, 499, "HERMES_SESSION_TOKEN_BUDGET"),
    ("HERMES_SESSION", None, 499, "HERMES_SESSION_USAGE_UNKNOWN"),
    ("VISIBLE", 1500, 499, "HERMES_SESSION_USAGE_UNKNOWN"),
    ("HERMES_SESSION", 1500, 513, "PROVIDER_TOKEN_BUDGET"),
    ("HERMES_SESSION", True, 499, "INVALID_PROVIDER_USAGE"),
])
def test_hermes_total_is_distinct_from_visible(scope, total, visible, reason):
    reply = BackendReply(b"{}", output_tokens=500, visible_output_tokens=visible,
                         total_tokens=total, output_tokens_scope=scope)
    assert EventAdvisoryPolicy(max_hermes_session_tokens=1500).reply_budget_reason(reply) == reason
    if reason == "HERMES_SESSION_TOKEN_BUDGET":
        assert EventAdvisoryPolicy().reply_budget_reason(reply) is None


def test_market_receipt_and_native_center_navigation(workspace):
    from test_v15_client05_sol import _overview, _overview_cards
    from test_v15_client06c_release import _assert_budget

    from quant_agent_bridge.client05_interaction import CapturedMarket, overview_binding
    from quant_agent_bridge.market_review import MARKET_REVIEW_RESPONSE
    from quant_agent_bridge.outbox import SummaryDeliveryKey, SummaryDeliveryOutbox

    client = workspace.make()
    tick = NOW - NOW % 14_400_000
    rows = _overview_cards(synthetic=False, time=tick)
    view = _overview(rows, time=tick, synthetic=False)
    client.capture = lambda: CapturedMarket(view, rows, {})
    outbox = SummaryDeliveryOutbox(client.interaction.facade.state)
    key = SummaryDeliveryKey(HOME_CHAT, tick, "a" * 64, view.source_publication_sha256,
                             view.summary_id, view.universe_digest, "b" * 64)
    assert outbox.claim(key) is None
    outbox.finish(key, "PROVIDER_ACK", "om_client07_summary")
    origin = replace(workspace.origin, message_id="om_client07_summary")
    bind = _bind("overview", overview_binding(view), "BTCUSDT")
    calls = []

    def market(prompt, **kwargs):
        payload = json.loads(prompt)
        calls.append((payload["scope"], kwargs["model_requested"]))
        result = {"schema": MARKET_REVIEW_RESPONSE, "request_id": payload["request_id"],
                  "snapshot_id": payload["snapshot_id"], "thesis": "行情快照等待结构确认",
                  "limitation": "公开快照仅覆盖已收盘指标", "evidence_symbols": ["BTCUSDT"]}
        return BackendReply(json.dumps(result, ensure_ascii=False).encode())

    client.market_backend = market

    def action(value, **kwargs):
        return client.handle(origin, value, signing_key=SIGNING_KEY, **kwargs)["card"]["data"]

    queued = action(bind("market_ai"))
    assert "排队中" in _text(queued)
    client.tick(signing_key=SIGNING_KEY)
    verified = action(bind("market_ai"))
    assert "行情快照等待结构确认" in _text(verified)
    assert "更新" in _text(verified) and calls == [("overview", "fixture-v1")]

    click(client, workspace)
    client.tick(signing_key=SIGNING_KEY)
    overview = action(bind("refresh"))
    center = action(_buttons(overview)["center"])
    assert "行情确认 1" in _text(center)
    detail = action(_buttons(center)["detail"])
    assert "查看详情" not in _text(detail)
    assert "事件时间线" in _text(detail)
    assert "最近已核验研判" in _text(detail)
    assert "行情确认" in _text(detail)
    assert not {"track", "skip", "fast", "deep"} & _buttons(detail).keys()
    back = action(_buttons(detail)["page"])
    assert _buttons(back)["detail"] == _buttons(center)["detail"]
    assert "无机会记录" in _text(action(_buttons(back)["filter"], option="BTCUSDT"))
    assert "市场全景" in _text(action(_buttons(back)["overview"]))
    with pytest.raises(ValueError, match="AUDIENCE"):
        action(_buttons(center)["detail"] | {"page": 1})
    for rendered in (queued, verified, overview, center, detail, back):
        _assert_budget(rendered)
    _export("client07_opportunity_center.json", {"overview": overview, "summary_pending": queued,
                                                "summary_verified": verified, "center": center, "detail": detail})


@pytest.mark.parametrize(("market", "reason", "delivery", "expected"), [
    ("WATCH", None, None, "OBSERVING"), ("EXECUTABLE", None, None, "CONFIRMED"),
    ("INVALID", "EPISODE_EXPIRED", None, "EXPIRED"), ("INVALID", "STRUCTURAL_INVALIDATION", None, "INVALID"),
    ("WATCH", None, "SUPERSEDED", "CLOSED"), ("NO_SETUP", None, None, "DISCOVERED"),
])
def test_market_lifecycle_uses_canonical_evidence(market, reason, delivery, expected):
    from quant_agent_bridge.opportunity_center import lifecycle

    assert lifecycle({"market_status": market, "reasons": [reason] if reason else [],
                      "episode": {"expires_at_ms": NOW + 1}}, NOW, delivered_status=delivery) == expected


def test_fifteen_symbol_workspace_and_center_wire_budget(monkeypatch):
    from test_v15_client05_sol import _overview, _overview_cards
    from test_v15_client06c_release import _assert_budget

    from quant_agent_bridge.client05_cards import render_overview
    from quant_agent_bridge.client05_interaction import overview_binding
    from quant_agent_bridge.opportunity_center import OpportunityEntry, render_center

    monkeypatch.setenv("QUANT_FEISHU_TREND_LONG_IMAGE_KEY", "img_" + "a" * 128)
    view = _overview(_overview_cards(mixed=True), mixed=True)
    symbols = (*view.configured_symbols, "ADAUSDT", "DOGEUSDT", "XRPUSDT", "LTCUSDT", "TRXUSDT",
               "BNBUSDT", "AVAXUSDT", "ATOMUSDT", "SUIUSDT", "OPUSDT")
    price = "12." + "9876543210" * 9 + "987"
    tiny = "0." + "0" * 81 + "1234567890123"
    rows = tuple(
        replace(view.rows[1], symbol=symbol, disposition="WATCH", direction="LONG", latest_price=price,
                funding_rate="+0.0001%", observed_oi_base=price, observed_spread_usdt=tiny, atr_4h=tiny,
                dominant_blocker_zh="等待十五分钟收盘确认回踩条件，同时复核流动性与标记价是否有效",
                change_4h_available=True, change_4h_pct="+99.99%")
        for symbol in symbols
    )
    view = replace(view, configured_symbols=symbols, rows=rows, evidence_lane="GENUINE", watch_count=15,
                   executable_count=0, no_setup_count=0, source_blocked_count=0, invalid_count=0)
    action = _bind("overview", overview_binding(view), symbols[-1])
    overview = render_overview(view, action=action, selected=symbols[-1], ai_state="COMPLETE", center=True,
                               review=("市场观察" * 40, "反向证据" * 30, NOW), notice="已切换至最新发布")
    assert _buttons(overview)["center"] == action("center") and "4H ATR 15/15" in _text(overview)
    _assert_budget(overview)

    card, _ = _qualified_candidate()
    entries = tuple(OpportunityEntry("mock_fixture_" + str(i), card | {"symbol": symbol}, "OBSERVING",
                                      "WATCH" if i % 2 else "SKIP", NOW) for i, symbol in enumerate(symbols))
    action = _bind("center", "c" * 64, None)
    pages = {f"center_page_{page + 1}": render_center(entries, symbols=symbols, page=page, action=action)
             for page in range(3)}
    for index, page in enumerate(pages.values()):
        _assert_budget(page)
        assert symbols[index * 5] in _text(page)
        assert f"第 {index + 1}/3 页" in _text(page)
        assert "观察 15" in _text(page)
    _export("client07_workspace_stress.json", pages | {"overview_15": overview})


def test_newer_market_revision_wins_before_async_patch(workspace):
    def patch(*_):
        pytest.fail("a stale verified result attempted to overwrite newer market evidence")

    client = workspace.make(transport=patch)
    click(client, workspace)
    # Verify first, then inject a terminal publication before attempting delivery.
    original_delivery = client._deliver_one
    client._deliver_one = lambda _: None
    client.tick(signing_key=SIGNING_KEY)
    assert client.workspace.outcome(workspace.key)["state"] == "VERIFIED"
    ended = replace(workspace.anchor, revision=2, lifecycle_status="INVALID")
    workspace.outbox.claim(ended)
    workspace.outbox.finish(ended, "PROVIDER_ACK")
    client._deliver_one = original_delivery
    client.tick(signing_key=SIGNING_KEY)
    assert client.workspace.outcome(workspace.key)["delivery"] == "STALE"
    assert "toast" in click(client, workspace)
    assert workspace.outbox.current_status(ORIGINAL)["is_terminal"]
