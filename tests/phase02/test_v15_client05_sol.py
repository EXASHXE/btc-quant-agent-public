"""Deterministic CLIENT-05 SOL cases and native callback regression."""

import hmac
import json
import os
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal as D
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

import pytest
from test_i1_monitoring import radar_response
from test_v13_client01_unified_feishu import _verified_advisory
from test_v13_market_summary import _bar_4h, _card
from test_v15_client03b_ai_fix import _watch_card_unestablished_tp1
from test_w2_fix_b1_integration import NOW, TICK, _candidate, _publish
from test_w2_g2_native_runtime_5sym import GATEWAY_KEY, running
from test_w2_p0_daily_use_hardening import SENDER, SIGNING_KEY, interaction  # noqa: F401

from quant_agent_bridge.client05_cards import render_inspection, render_opportunity, render_overview
from quant_agent_bridge.client05_interaction import (
    Client05Interaction,
    bind_actions,
    capture_latest,
    overview_binding,
)
from quant_agent_bridge.event_advisory import (
    BackendReply,
    FixtureAdvisoryV2Backend,
    advisory_prompt_v2,
    verify_advisory_v2,
)
from quant_agent_bridge.event_llm_gate import EventAdvisoryGate, EventAdvisoryPolicy
from quant_agent_bridge.exit_math_view import verify_exit_math
from quant_agent_bridge.facade import BridgeError
from quant_agent_bridge.feishu_card import render_opportunity_candidate
from quant_agent_bridge.feishu_interaction import FeishuGatewayIngress
from quant_agent_bridge.hermes_adapter import HOME_CHAT
from quant_agent_bridge.hermes_runs_client import (
    ADVISORY_SESSION,
    CREDENTIAL_NAME,
    MARKET_REVIEW_SESSION,
    hermes_loopback_advisory_backend,
    hermes_market_review_backend,
)
from quant_agent_bridge.market_review import MARKET_REVIEW_REQUEST, MARKET_REVIEW_RESPONSE
from quant_agent_bridge.market_summary_view import (
    build_market_summary_view,
    extract_causal_4h_change_from_bars,
)
from quant_agent_bridge.unified_opportunity_view import build_unified_opportunity_view
from quant_core.collector import ORIGIN_FIXTURE, QA
from quant_core.model import DEFAULT_POLICY, encode
from quant_core.monitoring_contracts import LockedAccountContextProvider
from quant_core.opportunity_triage import TriageCandidate, triage_opportunities
from quant_core.risk_v1 import market_plan
from quant_transport.routes import DAILY_USE_SYMBOLS

OVERVIEW = int(datetime(2026, 12, 6, tzinfo=UTC).timestamp() * 1000)
PLAN = OVERVIEW + 2 * 3_600_000
MARKET = (
    ("BTCUSDT", "43092.80", "-0.00003", "114641.72", "0.10"),
    ("ETHUSDT", "1328.95", "0.000028", "2583105.22", "0.01"),
    ("SOLUSDT", "56.592", "-0.000011", "10330564.07", "0.01"),
    ("HYPEUSDT", "58.832", "0.00005", "5123747.46", "0.001"),
    ("LINKUSDT", "7.265", "0.00010", "7140124.93", "0.001"),
)
SYNTH_TOKEN = "fixture-client05-hermes-auth"
ID = "run_" + "7" * 32


def _with_observations(card, price, funding, oi, spread):
    card["card_context"].update(
        mark={"values": {"markPrice": price, "lastFundingRate": funding}},
        quote={"values": {"bidPrice": str(D(price) - D(spread)), "askPrice": price}},
        oi={"values": {"openInterest": oi}},
    )
    return card


def _overview_cards(*, mixed=False, synthetic=True, time=OVERVIEW):
    def one(symbol, price, funding, oi, spread):
        state, reason = {
            "ETHUSDT": ("WATCH", "INDEPENDENT_15M_PENDING"),
            "SOLUSDT": ("EXECUTABLE", "SETUP_FOUND"),
            "HYPEUSDT": ("SOURCE_BLOCKED", "COLLECT_TIMEOUT"),
            "LINKUSDT": ("INVALID", "STRUCTURAL_INVALIDATION"),
        }.get(symbol, ("NO_SETUP", "NO_FAMILY_MATCH")) if mixed else (
            "NO_SETUP", "REGIME_NOT_DIRECTIONAL" if symbol == "SOLUSDT" else "NO_FAMILY_MATCH"
        )
        args = {"evidence": QA, "origin": ORIGIN_FIXTURE} if synthetic else {}
        card = _card(symbol, time, status=state, regime_state="UNCLEAR", reasons=[reason],
                     price=price, as_of_offset=0, cutoff_offset=0, **args)
        if state != "SOURCE_BLOCKED":
            _with_observations(card, price, funding, oi, spread)
        else:
            card["card_context"] = {}
        return card

    return {item[0]: one(*item) for item in MARKET}


def _overview(cards, *, time=OVERVIEW, mixed=False, synthetic=True):
    changes = {}
    if mixed:
        card = cards["BTCUSDT"]
        changes["BTCUSDT"] = extract_causal_4h_change_from_bars(
            (_bar_4h("BTCUSDT", time, "43000", "43092.80"),),
            bar_cutoff_ms=time, as_of_ms=time,
            source_publication_sha256=card["evaluation_receipt"]["source_publication_sha256"],
        )
        card["features_view"] = {"background_1d": {"tone": "ABOVE_EMA"}}
        card["current_regime_4h"] = {"state": "UP"}
    return build_market_summary_view(
        configured_symbols=DAILY_USE_SYMBOLS, tick_ms=time, now_ms=time, cards=list(cards.values()),
        allow_synthetic=synthetic, causal_4h_change_by_symbol=changes,
    )


def _illustration(direction="LONG"):
    long = direction == "LONG"
    card = _card("BTCUSDT", PLAN, status="EXECUTABLE", regime_state="DOWN" if long else "UP",
                 reasons=[], evidence=QA, origin=ORIGIN_FIXTURE, as_of_offset=0, cutoff_offset=0)
    card["episode"] = {"episode_id": card["episode_id"], "direction": direction, "family": "TREND_PULLBACK",
                       "horizon_lane": "INTRADAY", "expires_at_ms": PLAN + 45 * 60_000}
    card["policy"] = DEFAULT_POLICY.data()
    card["plan"] = {
        "schema": "CLIENT05_ILLUSTRATIVE_COST_V1", "direction": direction,
        "entry_fill": "43500", "entry_low": "43425.1" if long else "43444.4",
        "entry_high": "43555.6" if long else "43574.9", "hard_stop": "42980" if long else "44020",
        "atr_4h": "1087.58", "spread_usdt": "0.10", "open_interest_base": "115032.68",
        "illustrative_cost_r": "0.07",
        "targets": [{"label": f"TP{i}", "price": price, "net_r": net, "exit_fraction": fraction}
                    for i, (price, net, fraction) in enumerate(zip(
                        ("44150", "44462", "44852") if long else ("42850", "42538", "42148"),
                        ("1.18", "1.78", "2.53"), ("0.50", "0.30", "0.20"), strict=True), 1)],
    }
    return _with_observations(card, "43503.00", "0.00005", "115032.68", "0.10")


def _b2_model(direction, policy=DEFAULT_POLICY):
    card = _illustration(direction)
    plan, sign = card["plan"], 1 if direction == "LONG" else -1
    best = D(43498) if sign == 1 else D(43502)
    bid, ask = (best - D("0.10"), best) if sign == 1 else (best, best + D("0.10"))

    def observation(values):
        return {"values": values, "receipt_id": values.get("receipt_id", "mock-book")}

    market = SimpleNamespace(
        evaluated_ms=PLAN,
        bars={"5m": [SimpleNamespace(close=best)] * 4},
        context={
            "instrument": observation({"filters": {
                "PRICE_FILTER": {"tickSize": "0.10", "minPrice": "0.10", "maxPrice": "1000000"},
                "LOT_SIZE": {"stepSize": "0.001", "minQty": "0.001", "maxQty": "100000"},
                "MIN_NOTIONAL": {"notional": "5"},
            }}),
            "quote": observation({"bidPrice": bid, "askPrice": ask}),
            "depth": observation({"bids": [[bid, "2"]], "asks": [[ask, "2"]]}),
            "mark": observation({
                "markPrice": best, "indexPrice": best, "lastFundingRate": "0.00005",
                "nextFundingTime": PLAN + 8 * 3_600_000, "receipt_id": "mock-mark",
            }),
            "funding": observation({"rows": [], "receipt_id": "mock-funding"}),
            "oi": observation({"openInterest": "115032.68"}),
            "oi_history": observation({"rows": [], "omitted_periods": []}),
        },
    )
    episode = {
        "sign": sign, "atr14": "120",
        "entry_band_unrounded": [plan["entry_low"], plan["entry_high"]],
        "hard_stop_unrounded": plan["hard_stop"],
        "obstacles": {"first": {"frame": "4h", "price": "46100" if sign == 1 else "40700"}},
    }
    model, _ = market_plan(market, episode, policy, frozen_targets=[
        {"label": row["label"], "price": row["price"]} for row in plan["targets"]
    ])
    card["plan"] = model | {"direction": direction, "atr_4h": "1087.58"}
    return card


def _payloads(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _payloads(value)
    elif isinstance(node, list):
        for value in node:
            yield from _payloads(value)


def _buttons(card):
    return {el["value"]["action"]: el["value"] for el in _payloads(card) if el.get("type") == "callback"}


def _text(card, *, expanded=True):
    elements = card["body"]["elements"]
    if not expanded:
        elements = [item for item in elements if item["tag"] != "collapsible_panel"]
    return "\n".join(el["content"] for el in _payloads([card["header"], *elements]) if "content" in el)


def _bind(surface, snapshot, symbol):
    return bind_actions(surface, snapshot, chat_id=HOME_CHAT, sender_open_id=SENDER, signing_key=SIGNING_KEY,
                        symbol=symbol)


def _render_scenario(card, **kwargs):
    view = build_unified_opportunity_view(card, now_ms=kwargs.pop("now", PLAN))
    binder = _bind("candidate", card["card_id"], card["symbol"])
    return render_opportunity(view, card, action=binder, **kwargs)


def _export(name, data):
    if destination := os.environ.get("QUANT_CLIENT05_EXPORT_DIR"):
        (Path(destination) / name).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def test_comparison_native_cases():
    cards = _overview_cards()
    summary = _overview(cards)
    mixed = _overview(_overview_cards(mixed=True), mixed=True)
    shown = render_overview(summary, action=_bind("overview", overview_binding(summary), "BTCUSDT"))
    shown_mixed = render_overview(mixed, action=_bind("overview", overview_binding(mixed), "BTCUSDT"))
    assert "43,092.80" in _text(shown)
    assert "候选观察" in _text(shown) and summary.watch_count == 0
    assert all(token in _text(shown) for token in ("−0.003%", "+0.0028%", "10.33M SOL", "4H 方向不明"))
    assert all(token in _text(shown_mixed) for token in ("源阻断", "信号失效", "4H +0.22%", "1D &gt; EMA"))
    assert not any(row.change_4h_available for row in summary.rows)
    assert not any("OI变化" in _text(item) for item in (shown, shown_mixed))
    assert {item["tag"] for item in _payloads(shown) if "tag" in item} >= {
        "column_set", "collapsible_panel", "button", "select_static",
    }
    long = _illustration()
    short = _illustration("SHORT")
    assert _text(_render_scenario(long)).count("持仓上限 6h") == 1
    compact = _text(_render_scenario(long), expanded=False)
    assert all(token in compact for token in ("43,425.10–43,555.60", "1.18", "4H结构与计划相反"))
    assert "115.03K BTC" in _text(_render_scenario(long))
    assert all(token in _text(_render_scenario(long)) for token in ("4–12h", "全部止盈", "+1.70", "+1.63"))
    adverse = deepcopy(long)
    adverse["plan"].update(entry_fill="43551", schema="B2_MARKET_PLAN_V1")
    adverse_card = _render_scenario(adverse)
    legacy = build_unified_opportunity_view(adverse)
    assert legacy.targets[0].gross_r == "1.05" and legacy.targets[0].net_r == "1.18"
    assert "R 口径未核验" in _text(adverse_card) and "1.05" not in _text(adverse_card)
    assert "exit_scenarios" not in json.dumps(adverse_card)
    watch, context = _watch_card_unestablished_tp1("SOLUSDT")
    event, advisory = _verified_advisory(watch, context)
    verified = build_unified_opportunity_view(watch, market_context=context, event=event, advisory=advisory, now_ms=NOW)
    simulated_verified = replace(verified, evidence_lane="SYNTHETIC")

    inspection = cards["SOLUSDT"]
    blocked = _overview_cards(mixed=True)["HYPEUSDT"]
    precise = deepcopy(long)
    precise["plan"].update(atr_4h="1087.5800000012345678912345", hard_stop=None, targets=[])
    precise["card_context"].pop("oi")
    precise["plan"].pop("open_interest_base")
    invalid = deepcopy(long)
    invalid.update(market_status="INVALID", reasons=["STRUCTURAL_INVALIDATION"], plan=None)

    cases = {
        "overview_no_setup": shown,
        "overview_mixed": shown_mixed,
        "long_qualified_simulation": _render_scenario(long),
        "short_qualified_simulation": _render_scenario(short),
        "actual_b2_cost_model": _render_scenario(_b2_model("LONG")),
        "pre_trigger_watch": render_opportunity(replace(verified, evidence_lane="SYNTHETIC"), watch,
                                                action=_bind("candidate", watch["card_id"], watch["symbol"]),
                                                ai_state="NO_EVENT"),
        "inspection_no_setup": render_inspection(build_unified_opportunity_view(inspection), inspection,
                                                  action=_bind("inspection", inspection["card_id"], inspection["symbol"])),
        "inspection_source_blocked": render_inspection(build_unified_opportunity_view(blocked), blocked,
                                                        action=_bind("inspection", blocked["card_id"], blocked["symbol"])),
        "expired_opportunity": _render_scenario(long, now=PLAN + 3_600_000),
        "invalid_opportunity": _render_scenario(invalid),
        "ai_complete_genuine_schema_mock": render_opportunity(
            simulated_verified, watch, action=_bind("candidate", watch["card_id"], watch["symbol"]),
        ),
        "ai_policy_skip": _render_scenario(long, ai_state="POLICY_SKIP"),
        "ai_provider_failure": _render_scenario(long, ai_state="FAILED"),
        "ai_pending": _render_scenario(long, ai_state="PENDING", pending_action="fast"),
        "adverse_r_inconsistent": adverse_card,
        "long_precision_absent_fields": _render_scenario(precise),
    }
    exact = cases["long_precision_absent_fields"]
    assert "1087.5800000012345678912345" in _text(exact)
    assert "1087.5800000012345678912345" not in _text(exact, expanded=False)
    assert "已完成" in _text(cases["ai_complete_genuine_schema_mock"], expanded=False)
    assert "待数据源恢复" in _text(cases["inspection_source_blocked"])
    assert not _buttons(cases["expired_opportunity"])
    for payload in cases.values():
        assert payload["schema"] == "2.0"
        assert "模拟行情" in _text(payload, expanded=False)
        assert all(not el["expanded"] for el in _payloads(payload) if el.get("tag") == "collapsible_panel")
        assert not any(el.get("tag") == "img" for el in _payloads(payload))
        assert not any(el.get("tag") == "chart" for el in payload["body"]["elements"])
    composed = render_opportunity_candidate(long, client05=True)
    assert composed["card_unified"]["header"] == cases["long_qualified_simulation"]["header"]
    _export("comparison_cases.json", cases)


@pytest.mark.parametrize("direction", ["LONG", "SHORT"])
def test_b2_cost_and_fraction_verification_full_precision(direction):
    card = _b2_model(direction)
    plan = card["plan"]
    fractions = dict(zip(("TP1", "TP2", "TP3"), DEFAULT_POLICY.exit_fractions, strict=True))
    math = verify_exit_math(plan, direction, fractions)
    assert math.verified and len(math.scenarios) == 4
    assert math.scenarios[0][-1] == -1
    assert all(gross >= net for _, gross, net in math.targets)
    assert all(abs(scenario[-1] - source["net_r"]) < D("1e-25")
               for scenario, source in zip(math.scenarios, plan["conditional_paths"], strict=True))
    tampered = deepcopy(plan)
    tampered["targets"][0]["net_r"] += D("0.5")
    assert not verify_exit_math(tampered, direction, fractions).verified
    tampered = deepcopy(plan)
    tampered["conditional_paths"][-1]["net_r"] += D("0.5")
    assert not verify_exit_math(tampered, direction, fractions).scenarios


def _gateway_click(ingress, payload, *, index, stamp, option=None, sender=SENDER):
    document = {
        "schema": "2.0", "header": {"event_type": "card.action.trigger", "create_time": str(stamp)},
        "event": {"operator": {"open_id": sender}, "action": {"value": payload, "option": option},
                  "context": {"open_chat_id": HOME_CHAT, "open_message_id": "om_fixture"}},
    }
    raw = json.dumps(document).encode()
    nonce = f"client05-test-nonce-{index}"
    signature = hmac.digest(
        GATEWAY_KEY, f"QUANT_FEISHU_GATEWAY_V1\n{stamp}\n{nonce}\n".encode() + raw, "sha256",
    ).hex()
    result = ingress.handle(raw, timestamp=str(stamp), nonce=nonce, signature=signature)
    assert result["card"]["type"] == "raw"
    return result["card"]["data"]


def _mock_runs(private_state, *, hold=None, failure=False, oversized=False, fail_inspection=False, usage=None):
    requests = []
    credentials = private_state / "mock-credentials"
    credentials.mkdir(mode=0o700)
    token = credentials / CREDENTIAL_NAME
    token.write_text(SYNTH_TOKEN)
    token.chmod(0o600)

    class Hermes(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def respond(self, status, data, *, session=None):
            raw = json.dumps(data, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if session:
                self.send_header("X-Hermes-Session-Key", session)
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            assert self.path == "/v1/runs"
            assert self.headers["Authorization"] == f"Bearer {SYNTH_TOKEN}"
            session = self.headers["X-Hermes-Session-Key"]
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((session, request))
            self.respond(202, {"run_id": ID, "status": "started", "replayed": False}, session=session)

        def do_GET(self):
            assert self.path == f"/v1/runs/{ID}"
            session, request = requests[-1]
            common = {"object": "hermes.run", "run_id": ID}
            if (hold and not hold.is_set()) or failure:
                self.respond(200, common | {"status": "failed" if failure else "running"})
                return
            prompt = json.loads(request["input"])
            if session == MARKET_REVIEW_SESSION:
                if fail_inspection and prompt.get("scope") == "inspection":
                    self.respond(200, common | {"status": "failed"})
                    return
                assert prompt["schema"] == MARKET_REVIEW_REQUEST and "event" not in prompt
                content = json.dumps({
                    "schema": MARKET_REVIEW_RESPONSE, "snapshot_id": prompt["snapshot_id"],
                    "request_id": prompt["request_id"], "thesis": "已覆盖行情暂无入场形态。",
                    "limitation": "周期结构覆盖有限。", "evidence_symbols": [prompt["facts"][0]["symbol"]],
                }, ensure_ascii=False)
            else:
                assert session == ADVISORY_SESSION
                reply = FixtureAdvisoryV2Backend(model_executed=request["model"]).generate(
                    encode(prompt).encode(), model_requested=request["model"],
                    max_input_tokens=4096, max_output_tokens=512, timeout_ms=2000,
                )
                content = reply.output.decode()
                if oversized:
                    content = content + " " * 1600
            self.respond(200, common | {
                "status": "completed", "output": content,
                "usage": usage if usage is not None else {
                    "input_tokens": 500, "output_tokens": 1423, "reasoning_tokens": 1231,
                    "total_tokens": 1923, "cache_read_tokens": 40, "cache_write_tokens": 3,
                },
                "runtime": {"provider": "fixture-provider", "model": request["model"]},
            })

    return running(ThreadingHTTPServer(("127.0.0.1", 0), Hermes)), credentials, requests


def _qualified_candidate():
    card, _ = _candidate(symbol="ETHUSDT", entry="100", stop="95", tp1="120")
    card.update(market_status="EXECUTABLE", episode_state="EXECUTABLE")
    return card, radar_response(card, TICK)


def test_callback_native_result_routes_repeat_revision_and_notes(private_state, interaction):  # noqa: F811
    cards = _overview_cards(synthetic=False, time=TICK - TICK % 14_400_000)
    old = cards["SOLUSDT"]
    candidate, context = _watch_card_unestablished_tp1("SOLUSDT")
    qualified = _qualified_candidate()
    qualified_card, qualified_context = qualified
    lookup = dict(cards)
    details = {row["card_id"]: row for row in [*cards.values(), candidate, qualified_card]}
    interaction.facade = SimpleNamespace(
        state=private_state, latest_cards=lambda symbol=None: [lookup[symbol]] if symbol else list(lookup.values()),
        card_detail=details.__getitem__,
    )
    contexts = {candidate["card_id"]: context, qualified_card["card_id"]: qualified_context}
    interaction.market_context = lambda card_id: contexts.get(card_id)
    clock = [cards["BTCUSDT"]["evaluated_ms"] + 2_000]
    hold = Event()
    server, credentials, requests = _mock_runs(private_state, hold=hold, fail_inspection=True)
    with server as mock:
        policy = EventAdvisoryPolicy(enabled=True, advisory_version="v2", strong_model_requested="fixture-deep")
        client = Client05Interaction(
            interaction, clock_ms=lambda: clock[0], policy=policy, ledger=private_state / "reviews.sqlite",
            candidate_backend=hermes_loopback_advisory_backend(
                credentials, "fixture-provider", port=mock.server_port, poll_interval_s=0.01,
            ),
            market_backend=hermes_market_review_backend(
                credentials, "fixture-provider", port=mock.server_port, poll_interval_s=0.01,
            ), authorized=lambda: True,
        )
        gateway = FeishuGatewayIngress(
            interaction, nonce_store=private_state / "nonces.sqlite", gateway_key=GATEWAY_KEY,
            action_key=SIGNING_KEY, clock_ms=lambda: clock[0], client05=client,
        )
        index = 0

        def click(action, *, option=None):
            nonlocal index
            index += 1
            clock[0] += 1
            return _gateway_click(gateway, action, index=index, stamp=clock[0], option=option)

        def complete(action):
            until = monotonic() + 3
            while monotonic() < until:
                response = click(action)
                if "研判中" not in _text(response):
                    return response
                sleep(0.02)
            pytest.fail("mock advisory did not complete")

        initial = capture_latest(interaction).view
        binding = _bind("overview", overview_binding(initial), "BTCUSDT")
        assert "client05" not in _text(click(binding("refresh"))).lower()
        inspections = {}
        for symbol in DAILY_USE_SYMBOLS:
            selected = click(binding("select"), option=symbol)
            assert _buttons(selected)["inspect"]["symbol"] == symbol
            inspection = click(_buttons(selected)["inspect"])
            assert inspection["header"]["title"]["content"] == f"{symbol} · 单币检视"
            inspections["inspect_" + symbol] = inspection
        market_action = binding("market_ai")
        pending = click(market_action)
        assert "研判中" in _text(pending)
        assert click(market_action) == pending
        hold.set()
        completed = complete(market_action)
        assert "已覆盖行情暂无入场形态" in _text(completed)
        assert click(market_action) == completed and len(requests) == 1
        inspection = click(binding("inspect"))
        inspection_action = _buttons(inspection)["inspection_ai"]
        assert "研判中" in _text(click(inspection_action))
        inspection_failed = complete(inspection_action)
        assert "研判失败" in _text(inspection_failed) and len(requests) == 2
        note = click(_buttons(completed)["refresh"])
        assert "已核对最新发布" in _text(note)
        tampered = market_action | {"symbol": "ETHUSDT"}
        with pytest.raises(BridgeError, match="AUDIENCE"):
            click(tampered)
        # The Premium evidence used this publication timestamp. Keep its
        # revision independent of how many times the async fixture was polled.
        next_stamp = old["evaluated_ms"] + 62_022
        next_capture = _overview_cards(synthetic=False, time=next_stamp)
        for row in next_capture.values():
            row["evaluation_receipt"]["source_scan_id"] = 43
            row["evaluation_receipt"]["source_publication_sha256"] = "b" * 64
        lookup.update(next_capture)
        clock[0] = next_stamp + 1_000
        stale = click(market_action)
        assert "已切换至最新发布" in _text(stale) and len(requests) == 2

        lookup["SOLUSDT"] = candidate
        clock[0] = NOW
        cand = _bind("candidate", candidate["card_id"], "SOLUSDT")
        assessment, = triage_opportunities((TriageCandidate(candidate, context),), tick_ms=TICK, now_ms=NOW)
        assert assessment.admitted is False
        interaction.watchlist.retain_details(candidate, assessment=assessment)
        tracked = click(cand("track"))
        assert "已关注" in _text(tracked)
        assert "自动前置 · 结构符合 FAST" in _text(tracked) and "已完成" not in _text(tracked)
        assert click(cand("track")) == tracked
        skip = click(cand("skip_menu"))
        skip_buttons = [el["value"] for el in _payloads(skip) if el.get("type") == "callback"]
        skipped = click(next(item for item in skip_buttons if item.get("reason") == "risk"))
        assert "已跳过 · 风险偏高" in _text(skipped)
        assert interaction.watchlist.history(candidate["episode_id"])[-1].note == "风险偏高"
        denied = click(cand("deep"))
        assert "策略跳过" in _text(denied) and len(requests) == 2
        assert "研判中" in _text(click(cand("fast")))
        advice = complete(cand("fast"))
        assert "已完成" in _text(advice) and "候选观察" in _text(advice)
        assert len(requests) == 3
        lookup["SOLUSDT"] = old
        old_candidate = click(cand("track"))
        assert "历史快照" in _text(old_candidate) and not _buttons(old_candidate)
        lookup[qualified_card["symbol"]] = qualified_card
        qualified_assessment, = triage_opportunities(
            (TriageCandidate(qualified_card, qualified_context),), tick_ms=TICK, now_ms=NOW,
        )
        assert qualified_assessment.admitted is True
        interaction.watchlist.retain_details(qualified_card, assessment=qualified_assessment)
        deep = _bind("candidate", qualified_card["card_id"], qualified_card["symbol"])("deep")
        assert "研判中" in _text(click(deep))
        deep_done = complete(deep)
        assert "已完成" in _text(deep_done) and "行情侧达标" in _text(deep_done)
        assert requests[-1][1]["model"] == "fixture-deep"
        assert json.loads(requests[-1][1]["input"])["routing_tier"] == "STRONG"

    # Native callback results come from the actual handler. Mark mock
    # genuine-schema cards as simulated for the visual comparison export.
    flow = {"market_pending": pending, "market_complete": completed, "market_stale": stale,
            "candidate_saved": tracked, "candidate_skip_reason": skip, "candidate_skipped": skipped,
            "watch_fast_complete": advice, "candidate_stale": old_candidate,
            "inspection_provider_failure": inspection_failed, "qualified_deep_complete": deep_done, **inspections}
    for card in flow.values():
        if "模拟行情" not in _text(card, expanded=False):
            card["body"]["elements"].insert(0, {"tag": "markdown", "content": "模拟行情", "text_size": "notation"})
    _export("callback_cases.json", flow)


@pytest.mark.parametrize("mode", ["compact", "oversize", "failed", "missing-usage", "invalid-usage"])
def test_native_gate_reasoning_and_visible_limits(private_state, mode):
    card, context = _watch_card_unestablished_tp1("SOLUSDT")
    assessment, = triage_opportunities((TriageCandidate(card, context),), tick_ms=TICK, now_ms=NOW)
    bus, _ = _publish(private_state, "client05-usage", card, context)
    counters = {"missing-usage": {}, "invalid-usage": {"input_tokens": 10, "cache_read_tokens": True}}
    server, credentials, _ = _mock_runs(
        private_state, failure=mode == "failed", oversized=mode == "oversize", usage=counters.get(mode),
    )
    with server as mock:
        backend = hermes_loopback_advisory_backend(
            credentials, "fixture-provider", port=mock.server_port, poll_interval_s=0.01,
        )
        gate = EventAdvisoryGate(bus, EventAdvisoryPolicy(enabled=True, advisory_version="v2"), backend)
        result = gate.run_one_v2(clock_ms=lambda: NOW, load_card=lambda _: (card, context),
                                 load_context=lambda *_: {"assessment": assessment})
    if mode == "compact":
        assert result["delivery_label"] == "LLM_VERIFIED"
        usage = result["provider_usage"]
        assert usage["output_tokens_scope"] == "HERMES_SESSION"
        assert usage["reasoning_tokens"] == 1231 and usage["output_tokens"] == 1423
        assert usage["total_tokens"] == 1923 and usage["cache_read_tokens"] == 40
        assert usage["cache_write_tokens"] == 3 and usage["visible_output_tokens"] == "UNKNOWN"
    elif mode == "missing-usage":
        assert result["delivery_label"] == "LLM_VERIFIED"
        assert result["provider_usage"]["input_tokens"] == result["provider_usage"]["output_tokens"] == "UNKNOWN"
    else:
        assert result["card_a_delivery_ready"]
        assert "DETERMINISTIC_FALLBACK" in result["delivery_label"]
        assert result["reason"] == {
            "failed": "BACKEND_ERROR", "oversize": "PROVIDER_TOKEN_BUDGET", "invalid-usage": "INVALID_PROVIDER_USAGE",
        }[mode]
        if mode == "invalid-usage":
            assert result["provider_usage"]["input_tokens"] == "UNKNOWN"
            assert "output_tokens_scope" not in result["provider_usage"]


def test_usage_unknown_schema_and_numeric_binding():
    card, context = _watch_card_unestablished_tp1("SOLUSDT")
    event, _ = _verified_advisory(card, context)
    account = LockedAccountContextProvider().read()
    prompt = advisory_prompt_v2(event, account, tier="FAST", card=card, market_context=context, public_only=True)
    backend = FixtureAdvisoryV2Backend()
    reply = backend.generate(prompt, model_requested="fixture-v1", max_input_tokens=4096,
                             max_output_tokens=512, timeout_ms=2000)

    def verify(candidate):
        return verify_advisory_v2(candidate, event, account, tier="FAST", authoritative_numbers={"entry_fill": D(1)},
                                  now_ms=NOW, model_requested="fixture-v1", max_output_tokens=512)

    body = json.loads(reply.output)
    body["referenced_numbers"] = []
    clean = encode(body).encode()
    assert verify(BackendReply(clean, output_tokens_scope="HERMES_SESSION")).verification_status == "VERIFIED"
    with pytest.raises(ValueError, match="INVALID_ADVISORY_V2_REPLY"):
        verify(BackendReply(clean, output_tokens_scope="HERMES_SESSION", visible_output_tokens=513))
    with pytest.raises(ValueError, match="NUMBER_VALUE_TAMPERED"):
        verify(BackendReply(encode(body | {"referenced_numbers": [{"field": "entry_fill", "value": "2"}]}).encode()))
    with pytest.raises(ValueError, match="SCHEMA_MISMATCH"):
        verify(BackendReply(encode(body | {"extra": None}).encode()))
