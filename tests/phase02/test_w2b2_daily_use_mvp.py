"""Offline verification of durable human review and signed-GET history."""

from contextlib import contextmanager
from dataclasses import asdict
from hashlib import sha256
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import module_from_spec, spec_from_file_location
import json
import sqlite3
import ssl
from urllib.parse import parse_qsl, urlsplit

import pytest

from loopback import running
from test_i1_monitoring import TICK, radar_response
from test_i2_event_llm_gate import BUS_POLICY, NOW, candidate
from test_i3_layer2_readonly_account import (
    EMAIL_MARKER, KEY, SECRET, UID_MARKER, Clock, approval_policy, assert_no_secrets,
)
from test_runtime import pki  # noqa: F401
from test_s6_hermes import ACTOR, ASSETS, HOME_CHAT, SENDER, admit_home_turn, s5_plugin  # noqa: F401
from test_w2b1_triage_sizing_llm_guardian import _triage_card

from quant_agent_bridge.candidate_events import classify_candidate_events
from quant_agent_bridge.event_advisory import FixtureAdvisoryV2Backend
from quant_agent_bridge.event_llm_gate import EventAdvisoryGate, EventAdvisoryPolicy
from quant_agent_bridge.facade import BridgeError
from quant_agent_bridge.manual_journal import ManualTradeJournal
from quant_agent_bridge.opportunity_watchlist import INTENTION_NOTICE, WATCHLIST_DB, OpportunityWatchlist
from quant_agent_bridge.review_reconciliation import reconcile_review
from quant_agent_bridge.trade_memory import TRADE_MEMORY_DB, TradeMemory
from quant_core.event_bus import EventBus
from quant_core.exchange_history import EXCHANGE_HISTORY_DB, ExchangeHistoryStore
from quant_core.model import digest
from quant_core.monitoring_contracts import utc_timestamp
from quant_core.opportunity_triage import TriageCandidate, triage_opportunities
from quant_core.prospective_scorecard import CausalOutcome, ProspectiveScorecard, ProspectiveSignal, SIGNALS, TRADES
from quant_core.radar_runtime import radar_state_path
from quant_transport import layer2
from quant_transport.layer2_store import Layer2Store
from quant_transport.routes import HOST, TIME, SourceBlocked

SYMBOL = "BTCUSDT"
START = NOW - 20
THROUGH = NOW - 17
ACTOR_REF = "human:" + digest(["synthetic-human"])


def test_watchlist_survives_bus_purge_and_intention_never_realizes_pnl(private_state):
    event, card, _ = candidate()
    bus = EventBus(private_state / "events.sqlite", BUS_POLICY)
    bus.publish([event], now_ms=NOW)
    watch = OpportunityWatchlist(private_state / WATCHLIST_DB)
    request = dict(episode_id=card["episode_id"], symbol=SYMBOL, source_card_id=card["card_id"],
                   actor_principal=ACTOR_REF)
    first = watch.transition(**request, state="WATCH", idempotency_key="first", now_ms=NOW)
    duplicate = watch.transition(**request, state="WATCH", idempotency_key="second", now_ms=NOW + 1)
    skipped = watch.transition(**request, state="SKIP", idempotency_key="third", now_ms=NOW + 2)
    intended = watch.transition(**request, state="INTENDED_ACTION", idempotency_key="fourth", now_ms=NOW + 3)
    assert first == duplicate
    assert watch.transition(**request, state="WATCH", idempotency_key="second", now_ms=NOW + 4) == first
    assert watch.transition(**request, state="INTENDED_ACTION", idempotency_key="fourth", now_ms=NOW + 4) == intended
    with pytest.raises(BridgeError, match="WATCHLIST_IDEMPOTENCY_CONFLICT"):
        watch.transition(**request, state="SKIP", idempotency_key="second", now_ms=NOW + 5)
    with pytest.raises(BridgeError, match="REVIEW_HUMAN_PRINCIPAL_REQUIRED"):
        watch.transition(**(request | {"actor_principal": "quant:proactive:v1"}), state="WATCH",
                         idempotency_key="fifth", now_ms=NOW + 5)
    assert bus.outcome(event.event_id, now_ms=NOW + (BUS_POLICY.retention_seconds + 1) * 1000) is None
    reopened = OpportunityWatchlist(watch.path)
    assert reopened.history(card["episode_id"]) == (first, skipped, intended)
    assert reopened.entries() == (intended,)
    assert reopened.path.stat().st_mode & 0o777 == 0o600

    exchange = ExchangeHistoryStore(private_state / EXCHANGE_HISTORY_DB)
    summary = reconcile_review(
        episode_id=card["episode_id"], symbol=SYMBOL, watchlist=reopened, journal=ManualTradeJournal(private_state),
        scorecard_path=private_state / "scorecard.sqlite", exchange=exchange,
    )
    assert summary.intended_action and summary.status == "RECONCILIATION_PARTIAL"
    assert summary.exchange_history_status == "EXCHANGE_HISTORY_UNAVAILABLE"
    assert summary.user_trades == () and summary.realized_pnl is None and not exchange.path.exists()


def test_native_feishu_actions_and_disclosure(s5_plugin, private_state, write_card, monkeypatch):
    _, turn, bound = s5_plugin
    spec = spec_from_file_location("test_quant_daily_use", ASSETS / "plugins/quant-s5-daily-use/__init__.py")
    companion = module_from_spec(spec)
    spec.loader.exec_module(companion)
    plugin = companion.base_plugin()
    tools, hooks = {}, {}

    class Registry:
        def register_hook(self, name, handler):
            hooks[name] = handler

        def register_tool(self, *, name, toolset, schema, handler):
            tools[name] = (toolset, schema, handler)

    companion.register(Registry())
    assert hooks == {"pre_gateway_dispatch": plugin.capture_ingress, "pre_tool_call": plugin.guard_home_tools}
    assert set(tools) == plugin.TOOLS - {"skill_view", "skills_list"}
    toolset, schema, query = tools["quant_query"]
    assert toolset == plugin.TOOLSET and "daily_use" in schema["parameters"]["properties"]["kind"]["enum"]
    episode = {"episode_id": digest(["review-episode"]), "group_id": digest(["review-group"]), "symbol": SYMBOL}
    card = write_card(episode=episode, stamp=NOW - 1000)
    root = radar_state_path(private_state)
    root.mkdir(mode=0o700)
    policy = private_state / "synthetic-approved.json"
    policy.write_text(json.dumps({SENDER: {}}))
    policy.chmod(0o600)
    monkeypatch.setattr(plugin, "STATE", private_state)
    monkeypatch.setattr(plugin, "POLICY", policy)
    market_calls = []

    def native_market(**args):
        market_calls.append(args)
        return {"context": {"email": EMAIL_MARKER, "apiKey": KEY, "userId": UID_MARKER,
                            "balance": 73048, "note": f"public commentary uid={UID_MARKER}",
                            "funding_rate": "0.0003", "signature_text": SECRET}}

    monkeypatch.setattr(plugin, "_stage8_facade", lambda **_: type(
        "NativeMarket", (), {"market_context": staticmethod(lambda args: native_market(**args))}
    )())

    def call(review):
        return json.loads(query({"kind": "daily_use", "review": review}))

    def admit(review, msg_id, *, stamp=NOW):
        admit_home_turn(plugin, turn, bound, text="QUANT " + json.dumps(review), msg_id=msg_id, stamp=stamp)
        return call(review)

    selector = {"action": "details", "symbol": SYMBOL}
    bound.update({"HERMES_SESSION_PLATFORM": "feishu", "HERMES_SESSION_CHAT_ID": HOME_CHAT,
                  "HERMES_SESSION_ACTOR_ID": ACTOR, "HERMES_SESSION_KEY": "quant:proactive:v1"})
    assert call(selector) == {"error": "HERMES_ORIGIN_UNAUTHORIZED"}
    admit_home_turn(plugin, turn, bound)
    bound["HERMES_SESSION_ACTOR_ID"] = ""
    assert call(selector) == {"error": "HERMES_ORIGIN_UNAUTHORIZED"}
    bound["HERMES_SESSION_ACTOR_ID"] = ACTOR
    policy.write_text("{}")
    assert call(selector) == {"error": "HERMES_SENDER_UNAUTHORIZED"}
    policy.write_text(json.dumps({SENDER: {}}))
    details = call(selector)
    assert details["source_refs"]["source_card_id"] == card["card_id"]
    assert details["data"]["card_a"] and details["actor_principal"].startswith("human:")
    assert call({"action": "details", "episode_id": episode["episode_id"]}) == details
    assert json.loads(query({"kind": "card", "card_id": card["card_id"]}))["card_id"] == card["card_id"]

    selection = {"episode_id": episode["episode_id"]}
    assert call({"action": "track", **selection}) == {"error": "REVIEW_EXPLICIT_ACTION_REQUIRED"}
    actions = (("track", "WATCH"), ("skip", "SKIP"), ("intended_action", "INTENDED_ACTION"))
    for i, (action, state) in enumerate(actions):
        request = {"action": action, **selection, "note": "Review the plan."}
        result = admit(request, f"om_daily_{i}", stamp=NOW + i)
        assert result == call(request)
        assert result.get("data", {}).get("state") == state, result
        assert result["actor_principal"] == details["actor_principal"]
    assert result["data"]["notice"] == INTENTION_NOTICE
    assert len(OpportunityWatchlist(root / WATCHLIST_DB).history(episode["episode_id"])) == 3

    journal = {"action": "manual_journal", **selection, "journal_entry_id": "review_001",
               "event_kind": "TRADE_OPEN", "direction": "LONG", "note": "Human-reported review."}
    recorded = admit(journal, "om_daily_journal")
    assert recorded["data"] == {"journal_entry_id": "review_001", "event_kind": "TRADE_OPEN",
                                "provenance": "OWNER_MANUAL_REPORTED", "exchange_fill_status": "UNVERIFIED"}
    assert recorded == call(journal)
    note = journal | {"event_kind": "TRADE_NOTE", "note": "Wait for confirmation."}
    assert admit(note, "om_daily_note")["data"]["event_kind"] == "TRADE_NOTE"
    assert admit(note | {"note": f"Contact {EMAIL_MARKER}"}, "om_daily_reject") == {
        "error": "REVIEW_PRIVATE_OR_INVALID_TEXT",
    }

    TradeMemory(root / TRADE_MEMORY_DB).record(memory_id="memory_1", category="entry",
                                               lesson="Wait for confirmation.", symbol=SYMBOL,
                                               tags=["patience"], now_ms=NOW)
    question = f'Show BTC market, account, watchlist, journal and memory "confirmation". API key={KEY} {EMAIL_MARKER}'
    admit_home_turn(plugin, turn, bound, text=question, msg_id="om_daily_query")
    response = call({"action": "query"})
    assert response["data"]["market"]["context"] == {
        "note": "[REDACTED]", "funding_rate": "0.0003",
    }
    assert response["data"]["journal"][0]["event_kind"] == "TRADE_NOTE"
    assert response["data"]["watchlist"][0]["state"] == "INTENDED_ACTION"
    assert response["data"]["memory"][0]["memory_id"] == "memory_1"
    assert response["data"]["account"][0]["account_context_status"] == "UNAVAILABLE"
    assert market_calls == [{"symbol": SYMBOL}]
    assert_no_secrets(response)
    assert all(value not in json.dumps(response) for value in (ACTOR, SENDER, HOME_CHAT, "Human-reported review"))


def test_v2_gate_retains_validated_details_beyond_event_ttl(private_state):
    bus = EventBus(private_state / "events.sqlite", BUS_POLICY)
    card = _triage_card(status="WATCH")
    ctx = radar_response(card, TICK)
    event, = classify_candidate_events(card, ctx, tick_ms=TICK)
    assessment, = triage_opportunities([TriageCandidate(card, ctx)], tick_ms=TICK, now_ms=NOW)
    bus.publish([event], now_ms=NOW)
    gate = EventAdvisoryGate(bus, EventAdvisoryPolicy(enabled=True, advisory_version="v2", max_input_tokens=16384),
                             FixtureAdvisoryV2Backend())
    result = gate.run_one_v2(clock_ms=lambda: NOW, load_card=lambda _: (card, ctx),
                             load_context=lambda *_: {"assessment": assessment})
    assert result["advisory"]
    assert bus.outcome(event.event_id, now_ms=NOW + (BUS_POLICY.retention_seconds + 1) * 1000) is None
    saved_assessment, saved_advisory, public = OpportunityWatchlist(private_state / WATCHLIST_DB).details(card)
    assert saved_assessment == assessment
    assert saved_advisory.to_json_object() == result["advisory"]
    assert public


@contextmanager
def history_venue(leaf, clock, rows, *, statuses=None):
    calls, signatures = [], []
    statuses = {} if statuses is None else statuses

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            parsed = urlsplit(self.path)
            route = parsed.path
            valid = self.headers.get("Host") == HOST
            params = {}
            status = 200
            if route == TIME:
                valid &= not parsed.query and self.headers.get("X-MBX-APIKEY") is None
                body = {"serverTime": clock.wall}
            else:
                query, _, supplied = parsed.query.rpartition("&signature=")
                sig = hmac.new(SECRET.encode(), query.encode(), sha256).hexdigest()
                signatures.append(supplied)
                params = dict(parse_qsl(query))
                expected = {"timestamp", "recvWindow", "startTime", "endTime", "symbol", "limit"}
                if route == layer2.INCOME:
                    expected.add("page")
                valid &= (hmac.compare_digest(sig, supplied) and self.headers.get("X-MBX-APIKEY") == KEY
                          and params.keys() == expected and params["symbol"] == SYMBOL
                          and params["timestamp"] == str(clock.wall - 1) and params["recvWindow"] == "5000")
                low, high, limit = (int(params[key]) for key in ("startTime", "endTime", "limit"))
                offset = (int(params.get("page", "1")) - 1) * limit
                items = [row | {"uid": UID_MARKER, "email": EMAIL_MARKER, "apiSecret": SECRET}
                         for row in rows[route] if low <= row["time"] <= high]
                status = statuses.get(route, 200)
                body = items[offset:offset + limit] if status == 200 else {"message": SECRET}
            calls.append((self.command, route, valid, params))
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if status == 429:
                self.send_header("Retry-After", "10")
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(*leaf)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    with running(server):
        yield server.server_address[1], calls, signatures


def _wire_rows():
    trades = [{"symbol": SYMBOL, "id": 11 + i, "orderId": 51 + i, "time": START + i, "side": "SELL",
               "price": "100", "qty": "1.0", "realizedPnl": "2.50", "commission": "0.10",
               "commissionAsset": "USDT", "marginAsset": "USDT"} for i in range(3)]
    income = [{"symbol": SYMBOL, "incomeType": kind, "tranId": i + 200, "time": START, "asset": "USDT",
               "income": value, "tradeId": "11" if kind != "FUNDING_FEE" else ""}
              for i, (kind, value) in enumerate((("REALIZED_PNL", "2.50"), ("COMMISSION", "-0.10"),
                                                 ("FUNDING_FEE", "-0.02")))]
    orders = [{"symbol": SYMBOL, "orderId": 51, "time": START, "updateTime": START, "side": "SELL", "status": "NEW",
               "type": "LIMIT", "origQty": "1", "executedQty": "0", "avgPrice": "0", "clientOrderId": EMAIL_MARKER}]
    return {layer2.USER_TRADES: trades, layer2.INCOME: income, layer2.ALL_ORDERS: orders}


def test_https_get_history_resumes_and_local_reconciliation_is_separate(private_state, pki):
    ca, leaves = pki
    clock = Clock()
    rows = _wire_rows()
    exchange = ExchangeHistoryStore(private_state / EXCHANGE_HISTORY_DB)
    stop_store = Layer2Store(private_state / "account_cache.sqlite")
    with history_venue(leaves["good"], clock, rows) as (port, calls, signatures):
        denied = layer2.Layer2Transport(approval_policy(private_state, ca, port, clock), stop_store,
                                        clock=clock, boot="fixture")
        assert exchange.sync(denied, layer2.USER_TRADES, SYMBOL, start_ms=START, through_ms=THROUGH).reason == "LAYER2_NOT_AUTHORIZED"
        assert calls == [] and not exchange.path.exists()
        policy = approval_policy(private_state, ca, port, clock, allowed_get_routes=sorted(layer2.ALL_READ_ONLY_ROUTES))
        transport = layer2.Layer2Transport(policy, stop_store, clock=clock, boot="fixture")
        for route in (layer2.USER_TRADES, layer2.INCOME, layer2.ALL_ORDERS):
            for _ in range(8):
                reopened = ExchangeHistoryStore(exchange.path)
                progress = reopened.sync(transport, route, SYMBOL, start_ms=START, through_ms=THROUGH, limit=2, max_pages=1)
                assert progress.pages == 1
                if progress.status == "SYNC_COMPLETE":
                    break
                assert progress.status == "RECONCILIATION_PARTIAL"
            else:
                pytest.fail(f"History sync did not complete for {route}")

        assert {route for method, route, valid, _ in calls if method == "GET" and valid} == layer2.HISTORY_ROUTES | {TIME}
        assert all(method == "GET" and valid for method, _, valid, _ in calls)
        assert any(params.get("page") == "2" for _, route, _, params in calls if route == layer2.INCOME)
        count = len(calls)
        assert exchange.sync(transport, layer2.USER_TRADES, SYMBOL, start_ms=START, through_ms=THROUGH).pages == 0
        assert len(calls) == count
        rows[layer2.ALL_ORDERS][0].update(status="FILLED", executedQty="1", avgPrice="100", updateTime=THROUGH)
        revision = exchange.sync(transport, layer2.ALL_ORDERS, SYMBOL, start_ms=START, through_ms=THROUGH, refresh_orders=True)
        assert revision.status == "SYNC_COMPLETE"
        with pytest.raises(SourceBlocked, match="LAYER2_NOT_AUTHORIZED"):
            transport.history_page(layer2.HistoryPage(layer2.INCOME, "BNBUSDT", START, THROUGH, 10))
        for method in ("POST", "PUT", "DELETE"):
            with pytest.raises(SourceBlocked, match="LAYER2_GET_REQUIRED"):
                layer2.SyntheticCredentials(KEY, SECRET).sign(layer2.USER_TRADES, method=method, timestamp=NOW)
        with pytest.raises(SourceBlocked, match="LAYER2_ROUTE_FORBIDDEN"):
            layer2.require_read_only("/fapi/v1/order", "GET")

        card = _triage_card(status="WATCH")
        episode = card["episode_id"]
        watch = OpportunityWatchlist(private_state / WATCHLIST_DB)
        watch.transition(episode_id=episode, state="INTENDED_ACTION", symbol=SYMBOL, source_card_id=card["card_id"],
                         actor_principal=ACTOR_REF, idempotency_key="watch_qa", now_ms=NOW)
        journal = ManualTradeJournal(private_state)
        journal.record_event(trade_id="review_002", event_kind="TRADE_OPEN", operator_id=ACTOR_REF,
                             operator_event_id="manual_qa", symbol=SYMBOL, direction="LONG",
                             reported_venue_ms=NOW, linkage_type="NO_CARD_DISCRETIONARY", note="Exit review.",
                             realized_pnl_usdt="99999")
        scorecard = ProspectiveScorecard(private_state / "prospective_scorecard.sqlite")
        signal = ProspectiveSignal.from_card(card, TICK)
        assert scorecard.capture([signal]) == 1
        scorecard.complete(signal.sample_id, CausalOutcome("COMPLETED", utc_timestamp(NOW), "450", "-100", "75",
                                                           "HYPOTHETICAL_CAUSAL_NET_OF_COST"))
        selectors = dict(episode_id=episode, symbol=SYMBOL, watchlist=watch, journal=journal,
                         scorecard_path=scorecard.path, exchange=exchange, journal_entry_id="review_002",
                         sample_id=signal.sample_id, trade_ids=(11,), order_ids=(51,), income_ids=(("FUNDING_FEE", 202),),
                         through_ms=THROUGH)
        report = reconcile_review(**selectors, transport=transport)
        assert report.status == "RECONCILIATION_COMPLETE"
        assert report.exchange_history_status == "EXCHANGE_HISTORY_AVAILABLE" and report.intended_action
        assert (report.realized_pnl, report.fees, report.funding) == ({"USDT": "2.5"}, {"USDT": "0.1"}, {"USDT": "-0.02"})
        assert report.manual_journal_notes == (("review_002", "Exit review."),)
        assert report.hypothetical_mfe_mae_outcome["hypothetical_net_return_bps"] == "75"
        assert [row.trade_id for row in report.user_trades] == [11]
        assert report.historical_orders[0].status == "FILLED"
        assert_no_secrets(asdict(report), signatures)
        assert_no_secrets(repr(exchange.path.read_bytes()), signatures)
        assert exchange.path.stat().st_mode & 0o777 == 0o600
        assert len({path.stat().st_ino for path in (exchange.path, journal.path, scorecard.path)}) == 3
        with sqlite3.connect(scorecard.path) as db:
            assert db.execute(f"SELECT count(*) FROM {TRADES}").fetchone() == (0,)
            assert db.execute(f"SELECT hypothetical_net_return_bps FROM {SIGNALS}").fetchone() == ("75",)
        with sqlite3.connect(exchange.path) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            assert tables == {"user_trades", "income", "historical_orders", "history_cursors"}
        disabled = layer2.Layer2Transport(layer2.Layer2Policy(), stop_store, clock=clock)
        locked = reconcile_review(**selectors, transport=disabled)
        assert locked.exchange_history_status == "EXCHANGE_HISTORY_UNAVAILABLE"
        assert locked.realized_pnl is None and locked.user_trades == ()
        no_ids = reconcile_review(**(selectors | {"trade_ids": (), "order_ids": (), "income_ids": ()}), transport=transport)
        assert no_ids.exchange_history_status == "RECONCILIATION_PARTIAL" and no_ids.realized_pnl is None


@pytest.mark.parametrize("status", [403, 418, 429, 451])
def test_history_venue_stop_is_durable(private_state, pki, status):
    ca, leaves = pki
    clock = Clock()
    with history_venue(leaves["good"], clock, _wire_rows(), statuses={layer2.INCOME: status}) as (port, calls, _):
        policy = approval_policy(private_state, ca, port, clock, allowed_get_routes=sorted(layer2.ALL_READ_ONLY_ROUTES))
        path = private_state / "account_cache.sqlite"
        exchange = ExchangeHistoryStore(private_state / EXCHANGE_HISTORY_DB)
        first = layer2.Layer2Transport(policy, Layer2Store(path), clock=clock, boot="fixture")
        assert exchange.sync(first, layer2.INCOME, SYMBOL, start_ms=START,
                             through_ms=THROUGH).status == "EXCHANGE_HISTORY_UNAVAILABLE"
        assert [route for _, route, _, _ in calls] == [TIME, layer2.INCOME]
        reopened = layer2.Layer2Transport(policy, Layer2Store(path), clock=clock, boot="fixture")
        expected = "VENUE_COOLDOWN" if status == 429 else "STICKY_VENUE_STOP"
        assert exchange.sync(reopened, layer2.USER_TRADES, SYMBOL, start_ms=START, through_ms=THROUGH).reason == expected
        assert len(calls) == 2


def test_memory_bounds_source_links_and_read_only_retrieval(private_state):
    config = private_state / "strategy-config.json"
    config.write_text('{"risk":"fixed"}')
    before = config.read_bytes()
    memory = TradeMemory(private_state / TRADE_MEMORY_DB, max_entries=2)
    for entry, timestamp, symbol in (("older", NOW, "ETHUSDT"), ("second", NOW + 1, SYMBOL), ("first", NOW + 1, SYMBOL)):
        memory.record(memory_id=entry, category="execution", lesson="Wait for confirmation", error_pattern="Chasing",
                      symbol=symbol, tags=("Process",), linked_episode_id=digest(["episode"]), now_ms=timestamp)
    with pytest.raises(BridgeError, match="REVIEW_PRIVATE_OR_INVALID_TEXT"):
        memory.record(memory_id="bad", category="execution", lesson=f"UID {UID_MARKER} {SECRET} {EMAIL_MARKER}",
                      now_ms=NOW + 2)
    baseline = memory.path.read_bytes()
    entries = memory.retrieve(keywords="WAIT chasing", tag="process", symbol=SYMBOL)
    assert [entry.memory_id for entry in entries] == ["first", "second"]
    assert memory.retrieve(symbol="ETHUSDT") == () and memory.retrieve(limit=1) == entries[:1]
    assert memory.path.stat().st_mode & 0o777 == 0o600
    assert memory.path.read_bytes() == baseline and config.read_bytes() == before
    assert_no_secrets(repr(baseline))
