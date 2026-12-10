"""Shared deterministic test fixtures and helpers for phase02 tests."""

from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import ssl
from urllib.parse import parse_qsl, urlsplit

from loopback import running
from test_i1_monitoring import TICK, genuine_card, radar_response

from quant_agent_bridge import advisory_v3
from quant_agent_bridge.advisory_types import (
    DELIVERY_LABEL_FALLBACK,
    DELIVERY_LABEL_VERIFIED,
    FIXTURE_MODEL,
    UNKNOWN_MODEL,
    BackendReply,
    EventAdvisoryPolicy,
)
from quant_agent_bridge.advisory_v3 import (
    NumericReferenceV2,
    _make_advisory_v2,
    _source_references,
    build_authoritative_numbers,
)
from quant_agent_bridge.candidate_events import classify_candidate_events
from quant_core.collector import ORIGIN_FIXTURE, QA
from quant_core.event_bus import EventBus, EventBusPolicy
from quant_core.model import digest
from quant_core.monitoring_contracts import LockedAccountContextProvider
from quant_core.opportunity_triage import TriageCandidate, triage_opportunities
from quant_transport import layer2
from quant_transport.routes import HOST, TIME

NOW = TICK + 35_000
BUS_POLICY = EventBusPolicy(enabled=True, cooldown_seconds=0)
POLICY = EventAdvisoryPolicy(enabled=True, advisory_version="v2", max_input_tokens=16_384, max_output_tokens=2048)

SYMBOL = "BTCUSDT"
START = NOW - 20
THROUGH = NOW - 17
ACTOR_REF = "human:" + digest(["synthetic-human"])
_UNSET = object()


def _triage_card(
    tick=TICK,
    *,
    symbol="BTCUSDT",
    status="EXECUTABLE",
    direction="LONG",
    entry="100",
    stop="95",
    tp1="115",
    bid="99.95",
    ask="100.05",
    reasons=(),
    scan=1,
):
    card = genuine_card(tick, symbol=symbol, status=status, scan=scan)
    card["reasons"] = list(reasons)
    card["card_context"]["quote"]["values"] = {"bidPrice": bid, "askPrice": ask}
    card["card_context"]["mark"]["values"] = {"markPrice": entry, "lastFundingRate": "0.0001"}
    if status in ("WATCH", "EXECUTABLE"):
        card["episode"] = {
            "episode_id": card["episode_id"],
            "direction": direction,
            "expires_at_ms": tick + 3_600_000,
        }
        plan = {"direction": direction, "fee_rate_each_side": "0.0005"}
        if entry is not None:
            plan["entry_fill"] = entry
            plan["entry_low"] = bid
            plan["entry_high"] = ask
        if stop is not None:
            plan["hard_stop"] = stop
        plan["targets"] = [{"label": "TP1", "price": tp1, "net_r": "2.8"}] if tp1 is not None else []
        card["plan"] = plan
    return card


def _candidate(*, symbol="BTCUSDT", synthetic=False, **kwargs):
    card = _triage_card(symbol=symbol, status="WATCH", **kwargs)
    card["episode_id"] = card["episode"]["episode_id"] = digest(["wave2", symbol, TICK])
    context = radar_response(card, TICK)
    if synthetic:
        card["evidence"] = QA
        card["evaluation_receipt"].update(source_lane=QA, source_origin=ORIGIN_FIXTURE)
        context["context"].update(namespace="RESEARCH_OFFLINE", basis="SYNTHETIC")
    return card, context


def _publish(private_state, name, card, context):
    event, = classify_candidate_events(card, context, tick_ms=TICK)
    bus = EventBus(private_state / f"{name}.sqlite", BUS_POLICY)
    assert bus.publish([event], now_ms=NOW) == {event.event_id: "ENQUEUED"}
    return bus, event


def _assessment(card, context):
    assessment, = triage_opportunities([TriageCandidate(card, context)], tick_ms=TICK, now_ms=NOW)
    return {"assessment": assessment}


def _verified_advisory_for_event(
    event, card: dict, context: dict, *, model_requested: str = FIXTURE_MODEL, now_ms: int = NOW,
):
    account = LockedAccountContextProvider().read()
    nums = build_authoritative_numbers(event, card=card, market_context=context)
    refs = tuple(
        NumericReferenceV2(field=k, value=format(v, "f"))
        for k, v in list(nums.items())[:4]
    )
    return _make_advisory_v2(
        event,
        account,
        tier="FAST",
        delivery_label=DELIVERY_LABEL_VERIFIED,
        model_requested=model_requested,
        model_executed=model_requested,
        now_ms=now_ms,
        grounded_thesis=f"{event.symbol} deterministic observation grounded to core snapshot.",
        contradictory_evidence=("Higher-timeframe resistance remains overhead.",),
        uncertainty_notes=("Account context unavailable; verify exposure manually.",),
        failure_scenarios=("Break below hard stop invalidates setup.",),
        conditional_playbook="Wait for explicit deterministic confirmation before acting manually.",
        referenced_numbers=refs,
        verification_status="VERIFIED",
        evidence_refs=_source_references(event),
    )


def _fallback_advisory(event, account, *, tier="FAST", model_requested: str = FIXTURE_MODEL, now_ms: int = NOW):
    return _make_advisory_v2(
        event,
        account,
        tier=tier,
        delivery_label=DELIVERY_LABEL_FALLBACK,
        model_requested=model_requested,
        model_executed=UNKNOWN_MODEL,
        now_ms=now_ms,
        grounded_thesis=f"{event.symbol} deterministic core fallback.",
        contradictory_evidence=(),
        uncertainty_notes=("Advisory unavailable; deterministic core facts only.",),
        failure_scenarios=(),
        conditional_playbook="Refer strictly to deterministic core card levels.",
        referenced_numbers=(),
        verification_status="REJECTED_FALLBACK",
    )


def _v3_fixture_reply(prompt_bytes: bytes, **kwargs) -> BackendReply:
    body = json.loads(prompt_bytes.decode("utf-8"))
    symbol = body["symbols"][0]
    evidence = body["evidence"]
    ref = symbol + ".structure"
    if evidence.get(ref, ["UNAVAILABLE"])[0] == "UNAVAILABLE":
        ref = symbol + ".state"
    payload = {
        "schema": advisory_v3.RESPONSE,
        **{k: body[k] for k in advisory_v3.BINDINGS},
        "thesis": {"text": "趋势与触发条件需分开观察", "refs": [ref]},
        "supporting_evidence": [{"text": "结构方向不等同于设置成立", "refs": [ref, symbol + ".state"]}],
        "contradictory_evidence": [{"text": "尚缺触发确认", "refs": [symbol + ".state"]}],
        "conditional_scenarios": [{"text": "等待收盘结构进一步确认", "refs": [ref]}],
        "watch_conditions": [],
        "limitations": [{"text": "缺少真实订单流", "refs": [symbol + ".true_orderflow"]}],
        "numeric_refs": [],
    }
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    measured = advisory_v3.measure_visible_output(raw)
    assert measured is not None
    model = kwargs["model_requested"]
    return BackendReply(
        raw,
        model_requested=model,
        model_executed=model,
        provider_requested="fixture",
        provider_executed="fixture",
        execution_provenance="FIXTURE",
        identity_verified=True,
        identity_verification_reason="FIXTURE_IDENTITY",
        isolation_verified=True,
        skill_sha256=body["skill_sha256"],
        output_tokens_scope="HERMES_SESSION",
        input_tokens=400,
        output_tokens=600,
        reasoning_tokens=600 - measured["visible_output_tokens"],
        total_tokens=1000,
        **measured,
    )


def _capture_with_card(card: dict, context: dict):
    from quant_agent_bridge.client05_interaction import CapturedMarket
    from quant_agent_bridge.market_summary_view import SUMMARY_CADENCE_MS, build_market_summary_view
    from quant_agent_bridge.publication_manifest import PublicationManifestStore
    from quant_transport.routes import DAILY_USE_SYMBOLS

    receipt = card["evaluation_receipt"]
    cutoff = receipt["bar_cutoff_venue_ms"]
    tick = cutoff - (cutoff % SUMMARY_CADENCE_MS)
    pub_sha = receipt["source_publication_sha256"]
    scan_id = receipt["source_scan_id"]
    published_ms = receipt["source_published_venue_ms"]
    cards = {card["symbol"]: card}
    for sym in DAILY_USE_SYMBOLS:
        if sym in cards:
            continue
        other = genuine_card(cutoff, symbol=sym, status="NO_SETUP", scan=scan_id)
        other["evaluation_receipt"].update(
            source_publication_sha256=pub_sha,
            source_published_venue_ms=published_ms,
            bar_cutoff_venue_ms=cutoff,
            source_scan_id=scan_id,
        )
        other["evaluated_ms"] = published_ms
        cards[sym] = other
    view = build_market_summary_view(
        configured_symbols=DAILY_USE_SYMBOLS,
        tick_ms=tick,
        now_ms=published_ms,
        cards=list(cards.values()),
        contexts_by_symbol={card["symbol"]: context},
        latest_in_window=True,
    )
    rows = {row.symbol: row for row in view.rows}
    completed = [s for s in DAILY_USE_SYMBOLS if s in cards and rows.get(s) is not None and rows[s].valid_fact]
    manifest = PublicationManifestStore._manifest(
        source_publication_sha256=view.source_publication_sha256,
        source_scan_id=view.source_scan_id,
        bar_cutoff_venue_ms=cutoff,
        source_published_venue_ms=view.as_of_ms,
        expected_symbols=DAILY_USE_SYMBOLS,
        completed_symbols=completed,
        card_ids={s: cards[s]["card_id"] for s in completed},
    )
    return CapturedMarket(view, cards, {card["symbol"]: context}, publication_manifest=manifest)


def _verified_advisory(card: dict, context: dict, *, meta=None, now_ms: int = NOW):
    event, = classify_candidate_events(card, context, tick_ms=TICK)
    return event, _verified_advisory_for_event(event, card, context, now_ms=now_ms)


def _watch_card_unestablished_tp1(
    symbol: str = "SOLUSDT",
    *,
    tick_ms: int = TICK,
    scan: int = 1,
    direction: str = "SHORT",
    tp_reason: str = "PENDING_CONFIRMED_FEASIBILITY",
    tp2_reason: str | None = None,
    card_reasons: list[str] | None = None,
    market_status: str = "WATCH",
    episode_state: str = "CANDIDATE",
    hard_stop: str | None = "65.2800",
    trigger: dict | None = None,
    plan_schema: str | None = "B2_MARKET_PLAN_PREVIEW_V1",
    first_obstacle_price: str | None = None,
    first_obstacle_after_cost_r: str | None = None,
    remaining_to_first_obstacle: str | None = None,
    episode_direction: str | None = None,
    plan_obstacles: object = _UNSET,
    episode_obstacles: object = _UNSET,
    include_plan_obstacles: bool = True,
    include_episode_obstacles: bool = True,
    confirmation_line: str | None = None,
) -> tuple[dict, dict]:
    card, context = _candidate(symbol=symbol, scan=scan)
    entry_fill = "61.7800" if direction == "SHORT" else "64.2800"
    entry_low = "61.7800" if direction == "SHORT" else "64.0000"
    entry_high = "62.1000" if direction == "SHORT" else "64.2800"
    conf_line = confirmation_line or ("62.0000" if direction == "SHORT" else "64.0800")
    stop_val = "61.2800" if (direction == "LONG" and hard_stop == "65.2800") else hard_stop
    obs_price = first_obstacle_price or ("56.5000" if direction == "SHORT" else "70.5000")
    pivot_row = {
        "price": obs_price,
        "candle_end_ms": tick_ms - 14_400_000,
        "confirmed_ms": tick_ms,
        "receipt_id": 1,
        "confirmation_receipt_id": 2,
    }
    default_obstacles = {"4h": dict(pivot_row), "1d": None, "first": {"frame": "4h", **pivot_row}}
    resolved_plan_obs = default_obstacles if plan_obstacles is _UNSET else plan_obstacles
    resolved_ep_obs = default_obstacles if episode_obstacles is _UNSET else episode_obstacles
    plan = {
        "direction": direction,
        "entry_low": entry_low,
        "entry_high": entry_high,
        "hard_stop": stop_val,
        "invalidation_price": stop_val,
        "targets": [
            {"label": "TP1", "price": None, "status": "UNESTABLISHED", "reason": tp_reason},
            {"label": "TP2", "price": None, "status": "UNESTABLISHED", "reason": tp2_reason or tp_reason},
            {"label": "TP3", "price": None, "status": "UNESTABLISHED", "reason": tp_reason},
        ],
    }
    if include_plan_obstacles:
        plan["obstacles"] = resolved_plan_obs
    if plan_schema is not None:
        plan["schema"] = plan_schema
    if first_obstacle_after_cost_r is not None:
        plan["first_obstacle_after_cost_r"] = first_obstacle_after_cost_r
    if remaining_to_first_obstacle is not None:
        plan["remaining_to_first_obstacle_usdt_per_base"] = remaining_to_first_obstacle
    reasons = (
        list(card_reasons)
        if card_reasons is not None
        else (
            ["FIRST_OBSTACLE_ROOM_INSUFFICIENT", "TP1_AFTER_COST_R_INSUFFICIENT"]
            if tp_reason == "TARGET_BEYOND_FIRST_OBSTACLE"
            else ["INDEPENDENT_15M_PENDING"]
        )
    )
    ep_dir = episode_direction or direction
    episode = card["episode"] | {
        "direction": ep_dir,
        "confirmation_line": conf_line,
        "zone_low": entry_low,
        "zone_high": entry_high,
        "stop_buffer": "0.0200",
    }
    if include_episode_obstacles:
        episode["obstacles"] = resolved_ep_obs
    updated_card = card | {
        "market_status": market_status,
        "episode_state": episode_state,
        "trigger": trigger,
        "reasons": reasons,
        "plan": plan,
        "episode": episode,
        "card_context": {
            "quote": {"values": {"bidPrice": entry_fill, "askPrice": entry_fill}, "age_ms": 120},
            "mark": {"values": {"markPrice": entry_fill, "lastFundingRate": "0.000100"}, "age_ms": 150},
        },
    }
    return updated_card, context | {"market_status": market_status}


@contextmanager
def _open_orders_venue(
    leaf, clock, *, normal_orders, algo_orders=None, algo_status=200, normal_status=200, account_responses=None,
):
    from test_i3_layer2_readonly_account import EMAIL_MARKER, KEY, SECRET, UID_MARKER

    calls, signatures = [], []
    private = {"uid": UID_MARKER, "apiKey": KEY, "apiSecret": SECRET, "email": EMAIL_MARKER}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            parsed = urlsplit(self.path)
            route = parsed.path
            valid = self.headers.get("Host") == HOST
            code = 200
            if route == TIME:
                valid &= not parsed.query and self.headers.get("X-MBX-APIKEY") is None
                body = {"serverTime": clock.wall}
            else:
                query, _, supplied = parsed.query.rpartition("&signature=")
                sig = hmac.new(SECRET.encode(), query.encode(), sha256).hexdigest()
                signatures.append(sig)
                valid &= (
                    hmac.compare_digest(sig, supplied)
                    and self.headers.get("X-MBX-APIKEY") == KEY
                    and route in layer2.ALL_READ_ONLY_ROUTES
                    and parse_qsl(query) == [("timestamp", str(clock.wall - 1)), ("recvWindow", "5000")]
                )
                if route == layer2.OPEN_ORDERS:
                    code = normal_status
                    body = [row | private for row in normal_orders]
                elif route == layer2.OPEN_ALGO_ORDERS:
                    code = algo_status
                    body = [row | private for row in (algo_orders or [])] if code == 200 else {"code": -1100, "msg": "unsupported"}
                elif account_responses is not None and route in account_responses:
                    response = account_responses[route]
                    body = response | private if type(response) is dict else [row | private for row in response]
                else:
                    code = 404
                    body = {"msg": "unknown"}
            calls.append((self.command, route, valid))
            raw = json.dumps(body, separators=(",", ":")).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(*leaf)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    with running(server):
        yield server.server_address[1], calls, signatures


def _wire_rows():
    from test_i3_layer2_readonly_account import EMAIL_MARKER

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
