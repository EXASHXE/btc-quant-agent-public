"""Release-boundary regression tests for CLIENT06C."""

import json
from dataclasses import asdict, replace
from decimal import Decimal
from hashlib import sha256
from threading import Event, Semaphore
from types import SimpleNamespace

import pytest
from test_feishu_delivery import config_file
from test_i1_monitoring import radar_response
from test_runtime import pki  # noqa: F401
from test_v13_guardian_p0_fix import Clock, approval_policy, load_infra, private_json
from test_v15_client05_premium import _assert_native
from test_v15_client05_sol import (
    NOW,
    PLAN,
    TICK,
    _b2_model,
    _bind,
    _buttons,
    _export,
    _illustration,
    _overview,
    _overview_cards,
    _payloads,
    _qualified_candidate,
    _text,
    _verified_advisory,
)
from test_w2_p0_daily_use_hardening import SENDER, SIGNING_KEY

from quant_agent_bridge.client05_cards import render_inspection, render_opportunity, render_overview
from quant_agent_bridge.client05_interaction import (
    CapturedMarket,
    Client05Interaction,
    overview_binding,
)
from quant_agent_bridge.advisory_types import (
    DELIVERY_LABEL_VERIFIED,
    PROVIDER_USAGE_MINIMUMS,
    BackendReply,
    EventAdvisoryPolicy,
    valid_provider_usage,
)
from quant_agent_bridge.advisory_v3 import _make_advisory_v2, _source_references
from quant_agent_bridge.facade import BridgeError
from quant_agent_bridge.feishu_payload import interactive_request, request_bytes, tagged_objects
from quant_agent_bridge.feishu_sender import FeishuConfig, FeishuSender
from quant_agent_bridge.hermes_adapter import HOME_CHAT
from quant_agent_bridge.unified_opportunity_view import build_unified_opportunity_view
from quant_core.model import DEFAULT_POLICY, encode
from quant_core.monitoring_contracts import LockedAccountContextProvider
from quant_transport.routes import SourceBlocked

MAX_DESTINATION = "oc_" + "f" * 197
MAX_UUID = "qv080-" + "f" * 36


def budget(card):
    return len(request_bytes(interactive_request(card, MAX_DESTINATION, MAX_UUID))), tagged_objects(card)


def _assert_budget(card):
    _assert_native(card)
    assert not any("<br>" in node.get("content", "").lower() for node in _payloads(card))
    size, count = budget(card)
    assert size <= 28_000 and count <= 180, (size, count)


def test_full_overview_exceptions_numeric_extremes_review_and_all_controls(monkeypatch):
    view = _overview(_overview_cards(mixed=True), mixed=True)
    symbols = view.configured_symbols + ("ADAUSDT", "DOGEUSDT", "XRPUSDT", "LTCUSDT", "TRXUSDT",
                                         "BNBUSDT", "AVAXUSDT", "ATOMUSDT", "SUIUSDT", "OPUSDT")
    monkeypatch.setenv("QUANT_FEISHU_TREND_LONG_IMAGE_KEY", "img_" + "a" * 128)
    price = "12." + "9876543210" * 9 + "987"
    tiny = "0." + "0" * 81 + "1234567890123"
    detail = "等待十五分钟收盘确认回踩条件，同时复核流动性与标记价是否有效"
    rows = tuple(
        replace(view.rows[1], symbol=symbol, disposition="WATCH", direction="LONG", latest_price=price,
                funding_rate="+0.0001%", observed_oi_base=price, observed_spread_usdt=tiny,
                atr_4h=tiny, dominant_blocker_zh=detail, change_4h_available=True, change_4h_pct="+99.99%")
        for symbol in symbols
    )
    view = replace(view, configured_symbols=symbols, rows=rows, evidence_lane="GENUINE", watch_count=15,
                   executable_count=0, no_setup_count=0, source_blocked_count=0, invalid_count=0)
    mixed = replace(view, rows=(*rows[:-2], replace(rows[-2], disposition="SOURCE_BLOCKED"),
                                replace(rows[-1], disposition="INVALID")),
                    watch_count=13, source_blocked_count=1, invalid_count=1)
    monkeypatch.setattr("quant_agent_bridge.market_summary_view.SUPPORTED_SUMMARY_SYMBOLS", symbols)
    cards = {}
    for name, projected in (("fully_covered_watch", view), ("fully_covered_exceptions", mixed),
                            ("fully_covered_simulation", replace(view, evidence_lane="SYNTHETIC"))):
        action = _bind("overview", overview_binding(projected), symbols[-1])
        card = render_overview(projected, action=action, selected=symbols[-1], ai_state="COMPLETE",
                               review=("市场观察" * 40, "反向证据" * 30), notice="已切换至最新发布")
        cards[name] = card
        _assert_budget(card)
        text = _text(card)
        select, = (node for node in _payloads(card) if node.get("tag") == "select_static")
        assert [option["value"] for option in select["options"]] == list(symbols)
        assert all(phrase in text for phrase in ("4H ATR 15/15", "价差 15/15", "OI（基础币） 15/15", "+0.0001%", price, tiny))
        assert text.count(detail) == 15
        if projected.evidence_lane == "SYNTHETIC":
            assert select["disabled"] and not _buttons(card)
            assert "暂不可用" in text and "已完成" not in text
        else:
            assert _buttons(card) == {name: action(name) for name in ("select", "inspect", "market_ai", "refresh")}
            assert "市场观察" * 40 in text and "反向证据" * 30 in text
        if projected is mixed:
            assert all(copy in text for copy in ("源阻断 1", "信号失效 1", "配置", "币种集合", "发布"))
    bridge = Client05Interaction(None, clock_ms=lambda: view.as_of_ms, policy=EventAdvisoryPolicy(),
                                 ledger=None, capture=lambda: CapturedMarket(view, {}, {}, {}))
    action = _bind("overview", overview_binding(view), symbols[0])
    origin = SimpleNamespace(chat_id=HOME_CHAT, sender_open_id=SENDER)
    for symbol in symbols:
        response = bridge.handle(origin, action("select"), signing_key=SIGNING_KEY, option=symbol)["card"]["data"]
        select, = (node for node in _payloads(response) if node.get("tag") == "select_static")
        assert select["initial_option"] == symbol
    with pytest.raises(BridgeError, match="CLIENT05_ACTION_ARGUMENT"):
        bridge.handle(origin, action("select"), signing_key=SIGNING_KEY, option="OUTSIDEUSDT")
    _export("client06c_overview_stress.json", cards)


def _bound_b2(direction, nonstandard, *, atr=None):
    policy = replace(DEFAULT_POLICY, exit_fractions=tuple(map(Decimal, ("0.6175", "0.2825", "0.10")))) if nonstandard else DEFAULT_POLICY
    model = _b2_model(direction, policy)
    card, _ = _qualified_candidate()
    card.update(plan=model["plan"], policy=policy.data(), current_regime_4h=model["current_regime_4h"])
    card["episode"]["direction"] = direction
    if atr is not None:
        card["plan"]["atr_4h"] = atr
    context = radar_response(card, TICK)
    event, advisory = _verified_advisory(card, context)
    return card, context, event, advisory


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
@pytest.mark.parametrize("nonstandard", [False, True], ids=["standard", "nonstandard"])
def test_real_bound_b2_opportunity_verified_ai_and_action_notice(direction, nonstandard):
    card, context, event, advisory = _bound_b2(direction, nonstandard)
    view = build_unified_opportunity_view(card, market_context=context, event=event, advisory=advisory, now_ms=NOW)
    assert view.evidence_lane == "GENUINE" and view.advisory.state == "VERIFIED"
    action = _bind("candidate", card["card_id"], card["symbol"])
    cases = {}
    for name, notice in (("tracked", "已关注"), ("skipped", "已跳过 · 风险偏高")):
        rendered = render_opportunity(view, card, action=action, notice=notice)
        _assert_budget(rendered)
        text = _text(rendered)
        assert advisory.grounded_thesis in text and notice in text and "已完成" in text
        assert all(copy in text for copy in ("单边费率", "毛值 / 净值", "毛 R / 净 R", "相对价位"))
        assert ("条宽近似" in text) is nonstandard
        assert _buttons(rendered) == {key: action(key) for key in ("track", "fast", "skip_menu", "deep")}
        cases[name] = rendered
    _export(f"client06c_b2_{direction.lower()}_{nonstandard}.json", cases)


def _long_bound_advisory(event, advisory, *, punctuation=False):
    def prose(seed, size):
        return (seed * (size // len(seed) + 1))[:size]

    original = advisory.to_json_object()
    reply = {name: original[name] for name in ("event_id", "core_market_status", "evidence_refs")} | {
        "grounded_thesis": prose("Market depth and price structure require continued observation. ", 800),
        "conditional_playbook": prose("Review market depth and closed candle structure with care. ", 600),
        "contradictory_evidence": ["价格与成交结构尚有差异"],
        "uncertainty_notes": [],
        "failure_scenarios": ["市场深度退化时走势可能失去延续性"],
        "referenced_numbers": [],
    }

    def verified():
        return _make_advisory_v2(
            event,
            LockedAccountContextProvider().read(),
            tier=advisory.routing_tier,
            delivery_label=DELIVERY_LABEL_VERIFIED,
            model_requested=advisory.model_requested,
            model_executed=advisory.model_executed,
            now_ms=NOW,
            grounded_thesis=reply["grounded_thesis"],
            contradictory_evidence=tuple(reply["contradictory_evidence"]),
            uncertainty_notes=tuple(reply["uncertainty_notes"]),
            failure_scenarios=tuple(reply["failure_scenarios"]),
            conditional_playbook=reply["conditional_playbook"],
            referenced_numbers=(),
            verification_status="VERIFIED",
            evidence_refs=_source_references(event),
        )

    if punctuation:
        reply.update(grounded_thesis="<>" * 400, conditional_playbook="<>" * 300,
                     contradictory_evidence=["<>" * 150], failure_scenarios=["<>" * 150],
                     uncertainty_notes=["<>" * 150, "<" * 239])
        result = verified()
        assert len(encode(result.to_json_object())) >= 3500
    else:
        initial = verified()
        remaining = (3799 - len(encode(initial.to_json_object())) - 2) // 6
        reply["uncertainty_notes"] = [prose("不同周期的信号可能发生分化。", remaining)[:300]]
        result = verified()
        assert 3793 <= len(encode(result.to_json_object())) <= 3800
    return result


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
@pytest.mark.parametrize("punctuation", [False, True], ids=["max-receipt", "escaped-markup"])
def test_maximum_valid_provider_reply_keeps_evidence_and_actions(direction, punctuation):
    atr = "1087." + "1234567890" * 9 + "1"
    card, context, event, advisory = _bound_b2(direction, True, atr=atr)
    long = _long_bound_advisory(event, advisory, punctuation=punctuation)
    view = build_unified_opportunity_view(card, market_context=context, event=event, advisory=long, now_ms=NOW)
    action = _bind("candidate", card["card_id"], card["symbol"])
    cards = {}
    for name, projection in (("live", view), ("simulated", replace(view, evidence_lane="SYNTHETIC"))):
        rendered = render_opportunity(projection, card, action=action,
                                      notice="已跳过 · 风险偏高", ai_state="COMPLETE")
        _assert_budget(rendered)
        if punctuation and name == "live":
            assert any(node.get("tag") == "div" for node in _payloads(rendered))
        text = _text(rendered)
        for line in (long.grounded_thesis, long.conditional_playbook, *long.failure_scenarios,
                     *long.contradictory_evidence, *long.uncertainty_notes):
            assert line in text
        assert "单边费率" in text and "条宽近似" in text and atr in text
        assert len([node for node in _payloads(rendered) if node.get("tag") == "chart"]) == 2
        assert _buttons(rendered) == ({key: action(key) for key in ("track", "fast", "skip_menu", "deep")}
                                     if name == "live" else {})
        cards[name] = rendered
    _export(f"client06c_b2_max_{direction.lower()}_{punctuation}.json", cards)


def test_early_warning_preserves_status_and_terminal_behavior():
    source = _illustration()
    view = build_unified_opportunity_view(source, now_ms=PLAN)
    rendered = render_opportunity(view, source)
    body = rendered["body"]["elements"]
    warning = next(i for i, element in enumerate(body) if "方向冲突" in str(element))
    targets = next(i for i, element in enumerate(body) if "分批止盈" in str(element))
    assert warning < targets and _text(rendered).count("方向冲突") == 1
    assert rendered["header"]["text_tag_list"][0]["text"]["content"] == "行情侧达标"
    terminal = render_opportunity(replace(view, market_status="INVALID", is_terminal=True), source)
    assert terminal["header"]["text_tag_list"][0]["text"]["content"] == "已失效"
    assert "方向冲突" not in _text(terminal)


@pytest.mark.parametrize(("state", "phrase"), [
    ("UNKNOWN", "状态待核实"), ("DISABLED", "未启用"), ("FAILED", "研判失败"),
    ("COMPLETE", "已完成"), ("PENDING", "研判中"),
])
def test_inspection_simulation_never_claims_live_ai(state, phrase):
    card = _illustration()
    view = build_unified_opportunity_view(card, now_ms=PLAN)
    action = _bind("inspection", card["card_id"], card["symbol"])
    kwargs = {"action": action, "ai_state": state, "review": ("模拟研判样本", "市场结构有限")}
    simulation = render_inspection(view, card, **kwargs)
    live = render_inspection(replace(view, evidence_lane="GENUINE"), card, **kwargs)
    _assert_budget(simulation)
    assert "暂不可用" in _text(simulation) and phrase not in _text(simulation)
    assert "模拟研判样本" not in _text(simulation) and not _buttons(simulation)
    assert phrase in _text(live) and set(_buttons(live)) == {"refresh", "inspection_ai", "overview"}


@pytest.mark.parametrize("scope", ["VISIBLE", "HERMES_SESSION"])
@pytest.mark.parametrize("field", list(PROVIDER_USAGE_MINIMUMS))
@pytest.mark.parametrize("invalid", [-1, True, "1", 1.0, 2**63])
def test_usage_rejects_noninteger_negative_and_out_of_range_counters(scope, field, invalid):
    assert not valid_provider_usage(BackendReply(b"{}", output_tokens_scope=scope, **{field: invalid}))


@pytest.mark.parametrize("scope", ["VISIBLE", "HERMES_SESSION"])
@pytest.mark.parametrize("field", list(PROVIDER_USAGE_MINIMUMS))
def test_usage_counter_minimum_and_optional_absence(scope, field):
    assert valid_provider_usage(BackendReply(b"{}", output_tokens_scope=scope, **{field: None}))
    assert valid_provider_usage(BackendReply(b"{}", output_tokens_scope=scope, **{field: 1}))
    assert valid_provider_usage(BackendReply(b"{}", output_tokens_scope=scope, **{field: 0})) is (
        PROVIDER_USAGE_MINIMUMS[field] == 0
    )


@pytest.mark.parametrize("scope", ["BOGUS", None, True, 1, ["VISIBLE"]])
def test_usage_scope_is_closed(scope):
    assert not valid_provider_usage(BackendReply(b"{}", output_tokens_scope=scope))


@pytest.mark.parametrize("kwargs", [
    {"input_tokens": 0}, {"output_tokens_scope": "BOGUS"}, {"output_tokens": -1},
    {"reasoning_tokens": True}, {"total_tokens": 0}, {"cache_read_tokens": -1},
    {"cache_write_tokens": "1"}, {"visible_output_tokens": 0}, {"input_tokens": 4097},
])
def test_manual_worker_never_verifies_invalid_or_over_budget_usage(private_state, kwargs):
    finished = Event()

    class Slot(Semaphore):
        def release(self, n=1):
            super().release(n)
            finished.set()

    bridge = Client05Interaction(SimpleNamespace(), clock_ms=lambda: NOW, ledger=private_state / "manual.sqlite",
                                 policy=EventAdvisoryPolicy(enabled=True), authorized=lambda: True)
    bridge.slot = Slot()
    action_id = "d" * 64

    def backend(*_, **__):
        return BackendReply(b"{}", **kwargs)

    def verify(_):
        pytest.fail("malformed usage reached content verification")

    assert bridge._job(action_id, b"{}", "fixture-v1", backend, verify) == ("PENDING", None)
    assert finished.wait(2)
    assert bridge._job(action_id, b"{}", "fixture-v1", backend, verify) == ("FAILED", None)


@pytest.mark.parametrize("field", ["native_radar_cards", "native_guardian_alerts"])
@pytest.mark.parametrize("value", [None, "true", 1, [], {}])
def test_renderer_optins_require_json_booleans(field, value):
    with pytest.raises(BridgeError, match="FEISHU_CONFIG_INVALID"):
        _config(**{field: value})


def _config(**flags):
    return FeishuConfig.from_bytes(json.dumps({
        "app_id": "cli_fixture", "app_secret": "fixture-secret", "receive_id": HOME_CHAT,
        "receive_id_type": "chat_id",
    } | flags).encode())


def test_radar_renderer_config_and_ingress_are_separate():
    card, context, event, advisory = _bound_b2("LONG", False)
    view = build_unified_opportunity_view(card, market_context=context, event=event, advisory=advisory, now_ms=NOW)
    bridge = FeishuSender(None)
    assert not bridge._native_radar_enabled(_config())
    assert not bridge._native_radar_enabled(_config(native_radar_cards=False, native_guardian_alerts=True))
    config = _config(native_radar_cards=True)
    assert bridge._native_radar_enabled(config)
    rendered = render_opportunity(view, card)
    kwargs = {
        "view": view, "revision": 1, "config": config, "review_audience": "ou_fixture",
        "review_signing_key": SIGNING_KEY, "include_trade_actions": False, "trade_mode": "DISABLED", "now_ms": NOW,
    }
    assert bridge._attach_unified_buttons(rendered, card, **kwargs) == (rendered, False, False)
    bound = FeishuSender(None, client05_audience=SENDER, client05_signing_key=SIGNING_KEY)
    native, attached, trade = bound._attach_unified_buttons(rendered, card, **kwargs)
    assert attached and not trade and set(_buttons(native)) == {"track", "fast", "skip_menu", "deep"}


@pytest.fixture
def offline_feishu(monkeypatch):
    messages = []

    def post(host, port, context, path, body, *, token=None):
        if "tenant_access_token" in path:
            return 200, {"code": 0, "tenant_access_token": "tok_fixture_offline"}
        messages.append(body)
        return 200, {"code": 0, "data": {"message_id": "om_fixture_offline"}}

    monkeypatch.setattr("quant_agent_bridge.feishu_sender.post_json", post)
    return messages


@pytest.mark.parametrize("flags", [{}, {"native_radar_cards": False}, {"native_radar_cards": True}])
def test_real_radar_sender_paths_use_the_same_pinned_config(private_state, monkeypatch, offline_feishu, flags):
    path = config_file(private_state, receive_id=HOME_CHAT, **flags)
    card, ctx, event, advisory = _bound_b2("LONG", False)
    facade = SimpleNamespace(state=private_state, latest_cards=lambda **_: [card])
    sender = FeishuSender(facade)
    monkeypatch.setattr("quant_agent_bridge.feishu_sender.time.time_ns", lambda: NOW * 1_000_000)
    bind = {
        "expected_receive_id": HOME_CHAT, "expected_config_sha256": sha256(path.read_bytes()).hexdigest(),
        "authorized": lambda: True,
    }
    assert sender.send_unified_opportunity(
        card=card, market_context=ctx, event=event, advisory=advisory,
        clock_ms=lambda: NOW, deadline_ms=NOW + 120_000, **bind,
    )["status"] == "SENT"
    summary = _overview(_overview_cards(synthetic=False), synthetic=False)
    assert sender.send_market_summary(
        summary, config_identity_sha256="a" * 64, clock_ms=lambda: summary.tick_ms + 1000,
        deadline_ms=summary.tick_ms + 120_000, **bind,
    )["status"] == "SENT"
    candidate, overview = (json.loads(body["content"]) for body in offline_feishu)
    if flags.get("native_radar_cards"):
        for body, rendered in zip(offline_feishu, (candidate, overview), strict=True):
            _assert_budget(rendered)
            assert len(request_bytes(body)) <= 28_000 and not _buttons(rendered)
            assert body["uuid"].startswith(("qv080-", "qv13s-"))
    else:
        assert "config" in candidate and "style" not in overview.get("config", {})
        assert not any(node.get("type") == "callback" for node in _payloads(candidate))


@pytest.mark.parametrize(("flags", "native"), [
    ({}, False), ({"native_radar_cards": True, "native_guardian_alerts": False}, False),
    ({"native_guardian_alerts": True}, True),
])
def test_guardian_main_uses_separate_config_and_sanitized_critical(
    private_state, pki, monkeypatch, capsys, offline_feishu, flags, native,  # noqa: F811
):
    runner = load_infra(monkeypatch, "run_guardian")
    clock = Clock()
    clock.wall = clock.wall // 60_000 * 60_000 + 5000
    ca, _ = pki
    policy = approval_policy(private_state, ca, 23001, clock)
    path = config_file(private_state, receive_id=HOME_CHAT, **flags)
    config = private_state / "guardian.json"
    private_json(config, {
        "enabled": True, "state": str(private_state), "layer2": asdict(policy),
        "feishu_config_path": str(path), "feishu_config_sha256": sha256(path.read_bytes()).hexdigest(),
        "receive_id": HOME_CHAT,
    })

    def unavailable(*_, **__):
        raise SourceBlocked("READ_TIMEOUT")

    monkeypatch.setattr(runner, "capture_guardian_context", unavailable)
    monkeypatch.setattr(runner, "SystemClock", lambda: clock)
    assert runner.main(["--config", str(config)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "GUARDIAN_ACCOUNT_UNAVAILABLE" and "guardian" not in result
    assert result["delivery"][0]["status"] == "SENT"
    payload, = offline_feishu
    rendered = json.loads(payload["content"])
    assert (rendered.get("schema") == "2.0") is native
    assert not _buttons(rendered)
    text = _text(rendered).replace(r"\_", "_") if native else payload["content"]
    assert "ACCOUNT_UNAVAILABLE_LOCKED" in text
    if native:
        _assert_budget(rendered)
        assert "无 AI" in _text(rendered)
    else:
        assert rendered["header"]["title"]["content"] == "PORTFOLIO · VENUE_HALT_OR_STALE_DATA · DETERMINISTIC_ALERT_NO_LLM"
        assert "Mark price" not in payload["content"]
    if not flags or native:
        _export(f"client06c_guardian_runtime_{native}.json", {"guardian_native" if native else "guardian_legacy": rendered})


@pytest.mark.parametrize("enabled", [False, True])
def test_radar_v2_bridge_cli_reads_renderer_flag(private_state, monkeypatch, capsys, offline_feishu, enabled):
    from quant_agent_bridge import cli

    path = config_file(private_state, receive_id=HOME_CHAT, native_radar_cards=enabled)
    card, context, _, _ = _bound_b2("SHORT", False)
    facade = SimpleNamespace(state=private_state, card_detail=lambda _: card, latest_cards=lambda **_: [card])
    monkeypatch.setattr(cli, "AgentFacade", lambda *_, **__: facade)
    monkeypatch.setattr("quant_agent_bridge.feishu_sender.radar_card_context", lambda *_, **__: context)
    monkeypatch.setattr("quant_agent_bridge.feishu_sender.time.time_ns", lambda: NOW * 1_000_000)
    result = cli.main([
        "send", "--state", str(private_state), "--card-id", card["card_id"], "--radar-v2",
        "--live-feishu", "--config", str(path), "--expected-receive-id", HOME_CHAT,
        "--expected-feishu-config-sha256", sha256(path.read_bytes()).hexdigest(),
    ])
    assert result == 0 and json.loads(capsys.readouterr().out)["status"] == "SENT"
    body, = offline_feishu
    card = json.loads(body["content"])
    assert (card.get("schema") == "2.0") is enabled
    assert not _buttons(card)
