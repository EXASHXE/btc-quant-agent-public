"""Offline Stage B acceptance. The only opener is a stateful in-memory USD-M double."""

import hashlib
import hmac
import http.client
import http.server
import io
import json
import re
import socket
import ssl
import subprocess
import threading
import urllib.error
import urllib.request
from dataclasses import replace
from decimal import Decimal as D
from email.message import Message
from urllib.parse import parse_qsl, urlsplit

import pytest
from quant_api.config import Config
from quant_api.execution_store import ExecutionReader
from quant_api.execution_worker import ExecutionWorker, StageBWorkerConfig

from quant_core.execution_kernel import (
    PINNED_PROXY_TERMINAL_FILTERS,
    AccountState,
    EffectiveFilterSpec,
    ExecutionDisabledError,
    IntentKind,
    ObservedFundingRecord,
    OrderState,
    OrderType,
    SignalIntent,
    TermBasis,
    TimeInForce,
)
from quant_transport.binance_usdm_live import (
    ALLOWED_LIVE_HOSTS,
    TESTNET_HOST,
    BinanceUsdmLiveAdapter,
    HttpsLiveOpener,
    LiveRequest,
    LiveRiskCaps,
    _ack,
    sign_usdm_query,
)
from quant_transport.clock import Sample
from quant_transport.layer2 import (
    ACCOUNT,
    BALANCE,
    INCOME,
    OPEN_ALGO_ORDERS,
    OPEN_ORDERS,
    POSITION_RISK,
    USER_TRADES,
)
from quant_transport.routes import HOST, PORT, TIME, SourceBlocked
from quant_transport.trade_routes import (
    ALGO_ORDER,
    ORDER,
    TradeMode,
    TradeOrderRequestV1,
    TradeOrderState,
)
from quant_transport.trade_transport import TradeCredentials, TradeTransportAdapter
from quant_transport.transport_v3 import Reply

SYMBOL = "SOLUSDT"
NOW = 1_765_000_000_000
LIVE = TradeMode.LIVE_OWNER_CONFIRMED
CREDS = TradeCredentials("synthetic_key_only", "synthetic_secret_only")
CAPS = LiveRiskCaps(D("500"), D("150"), 3, frozenset([SYMBOL]))
FILTER = EffectiveFilterSpec(
    SYMBOL,
    NOW - 1000,
    None,
    D(".01"),
    D(".01"),
    D(".01"),
    D("100"),
    D("5"),
    D("2"),
    D("5"),
    8,
    TermBasis.VERIFIED_EXCHANGE_SPEC,
    "synthetic-v1",
    "offline",
)
REQUEST = TradeOrderRequestV1(
    "entry_1", SYMBOL, "BUY", "BOTH", "LIMIT", "0.5000", "100.00", time_in_force="GTX"
)


def signal(name="one", side=1):
    return SignalIntent(
        "offline_hash",
        name,
        SYMBOL,
        side,
        NOW,
        D(100),
        D(2),
        D(".50"),
        D(99 if side > 0 else 101),
        "policy",
        "sizing",
    )


class SimulatedPowerLoss(BaseException):
    pass


def response(body, status=200, **headers):
    return Reply(status, headers, json.dumps(body).encode())


class Venue:
    host = HOST
    port = PORT
    verify_tls = True
    follow_redirects = False

    def __init__(self):
        self.ms = NOW
        self.calls = []
        self.orders = {}
        self.trades = []
        self.income = []
        self.wallet = D("400")
        self.pos = D(0)
        self.margin = "isolated"
        self.leverage = "3"
        self.post = None
        self.lookup = None
        self.delete = None
        self.stop_error = None
        self.on_readback = None
        self.age = 0
        self.stamp = None
        self.signatures = []
        self.requests = []

    def sample(self):
        return Sample(self.ms, self.ms - NOW)

    def fill(self, cid, qty, status):
        row = self.orders[cid]
        row["executedQty"] = str(D(row["executedQty"]) + D(qty))
        row.update(status=status, avgPrice="100", updateTime=self.ms)
        self.pos += D(qty) if row["side"] == "BUY" else -D(qty)
        fee = D(qty) * D(".02")
        self.wallet -= fee
        self.trades.append(
            {
                "id": len(self.trades) + 1,
                "symbol": SYMBOL,
                "orderId": row["orderId"],
                "time": self.ms,
                "qty": qty,
                "price": "100",
                "maker": True,
                "side": row["side"],
                "commissionAsset": "USDT",
                "commission": str(fee),
            }
        )

    def __call__(self, req):
        self.requests.append(req)
        if (req.host, req.port, req.verify_tls, req.follow_redirects) != (HOST, 443, True, False):
            pytest.fail("origin mismatch")
        method, path = req.method, req.path
        if path == TIME:
            if req.headers or req.query:
                pytest.fail("signed time")
            self.calls.append((method, path, {}))
            return response({"serverTime": self.ms})
        payload, digest = req.query.split("&signature=")
        self.signatures.append(digest)
        if not hmac.compare_digest(
            hmac.new(CREDS.api_secret.encode(), payload.encode(), hashlib.sha256).hexdigest(),
            digest,
        ):
            pytest.fail("bad signature")
        if req.headers != {"X-MBX-APIKEY": CREDS.api_key}:
            pytest.fail("bad headers")
        params = dict(parse_qsl(payload))
        if abs(int(params.pop("timestamp")) - self.ms) > 2 or int(params.pop("recvWindow")) > 5000:
            pytest.fail("incorrect venue timestamp")
        self.calls.append((method, path, params))
        if path == ACCOUNT:
            return response(
                {
                    "totalWalletBalance": str(self.wallet),
                    "snapshotTime": self.stamp or self.ms - self.age,
                }
            )
        if path == BALANCE:
            return response([{"asset": "USDT", "balance": str(self.wallet)}])
        if path == POSITION_RISK:
            return response(
                [
                    {
                        "symbol": SYMBOL,
                        "positionSide": "BOTH",
                        "marginType": self.margin,
                        "leverage": self.leverage,
                        "positionAmt": str(self.pos),
                        "markPrice": "100",
                        "entryPrice": "100",
                    }
                ]
            )
        if path == USER_TRADES:
            return response(self.trades)
        if path == INCOME:
            return response(self.income)
        if path in (OPEN_ORDERS, OPEN_ALGO_ORDERS):
            algo = path == OPEN_ALGO_ORDERS
            rows = [
                dict(o)
                for o in self.orders.values()
                if ("algoId" in o) == algo
                and o.get("status", o.get("algoStatus")) in ("NEW", "PARTIALLY_FILLED")
            ]
            if algo and rows and self.on_readback:
                self.on_readback(rows)
            return response(rows)
        if path not in (ORDER, ALGO_ORDER):
            pytest.fail("forbidden route")
        algo = path == ALGO_ORDER
        cid = (
            params.get("clientAlgoId")
            or params.get("origClientOrderId")
            or params.get("newClientOrderId")
        )
        if method == "GET":
            if self.lookup:
                return self.lookup()
            return (
                response(self.orders[cid]) if cid in self.orders else response({"code": -2013}, 400)
            )
        if method == "DELETE":
            if self.delete:
                return self.delete()
            self.orders[cid]["algoStatus" if algo else "status"] = "CANCELED"
            return response(self.orders[cid])
        if method == "PUT":
            self.orders[cid].update(origQty=params["quantity"], price=params["price"])
            return response(self.orders[cid])
        if algo and self.stop_error:
            return response({"code": self.stop_error}, 400)
        if cid in self.orders:
            pytest.fail("duplicate POST")
        identifier = len(self.orders) + 101
        common = {
            "symbol": SYMBOL,
            "side": params["side"],
            "positionSide": "BOTH",
            "updateTime": self.ms,
            "reduceOnly": params["reduceOnly"] == "true",
        }
        if algo:
            row = dict(
                **common,
                clientAlgoId=cid,
                algoId=identifier,
                orderType=params["type"],
                quantity=params["quantity"],
                triggerPrice=params["triggerPrice"],
                algoStatus="NEW",
            )
        else:
            row = dict(
                **common,
                clientOrderId=cid,
                orderId=identifier,
                type=params["type"],
                origQty=params["quantity"],
                executedQty="0",
                status="NEW",
                timeInForce=params.get("timeInForce"),
                price=params.get("price", "0"),
            )
        self.orders[cid] = row
        if self.post:
            return self.post(cid, row)
        if params["type"] == "MARKET" and common["reduceOnly"]:
            self.fill(cid, params["quantity"], "FILLED")
        return response(row)

    def posts(self):
        return [p for m, _, p in self.calls if m == "POST"]


def transport(venue, **changes):
    options = {
        "mode": LIVE,
        "live_opt_in": True,
        "trade_credentials": CREDS,
        "risk_caps": CAPS,
        "opener": venue,
        "clock": venue,
    }
    return TradeTransportAdapter(**(options | changes))


def worker(tmp_path, v, **changes):
    cfg = StageBWorkerConfig(tmp_path / "isolated" / "stage_b.sqlite", "offline", LIVE, **changes)
    return ExecutionWorker(
        cfg, live_adapter=transport(v).live, initial_cash=D(400), filters={SYMBOL: FILTER}
    )


def test_default_lock(tmp_path):
    v = Venue()
    with pytest.raises(SourceBlocked, match="DISABLED"):
        TradeTransportAdapter().submit(REQUEST)
    with pytest.raises(SourceBlocked, match="DISABLED"):
        BinanceUsdmLiveAdapter()
    with pytest.raises(ExecutionDisabledError):
        ExecutionWorker(Config(tmp_path), live_adapter=transport(v).live)
    assert not v.calls


@pytest.mark.parametrize(
    "change",
    [
        {"live_opt_in": False},
        {"live_opt_in": 1},
        {"trade_credentials": None},
        {"trade_credentials": TradeCredentials("NOT_CONFIGURED", "fake")},
        {"trade_credentials": TradeCredentials("fake", " ")},
        {"risk_caps": None},
        {"opener": None},
        {"recv_window": 5001},
    ],
)
def test_explicit_activation(change):
    v = Venue()
    with pytest.raises(SourceBlocked):
        transport(v, **change)
    assert not v.calls


@pytest.mark.parametrize(
    "change",
    [
        {"principal_usdt": 501},
        {"max_leverage": 6},
        {"max_order_notional": 0},
        {"symbols": frozenset()},
    ],
)
def test_invalid_caps(change):
    with pytest.raises(SourceBlocked):
        replace(CAPS, **change)


@pytest.mark.parametrize(
    "field,value",
    [("host", "localhost"), ("port", 80), ("verify_tls", False), ("follow_redirects", True)],
)
def test_pinned_origin(field, value):
    v = Venue()
    setattr(v, field, value)
    with pytest.raises(SourceBlocked):
        transport(v)
    assert not v.calls


@pytest.mark.parametrize(
    "path", ["leverage", "marginType", "positionMargin", "positionSide/dual", "allOrders"]
)
def test_b11_forbidden(path):
    v = Venue()
    adapter = transport(v).live
    for method in ("GET", "POST", "PUT", "DELETE"):
        with pytest.raises(SourceBlocked):
            adapter._send(method, "/fapi/v1/" + path)
    assert not v.calls


@pytest.mark.parametrize(
    "field,value", [("margin", "cross"), ("leverage", "4"), ("wallet", D(501))]
)
def test_readonly_policy(field, value):
    v = Venue()
    setattr(v, field, value)
    with pytest.raises(SourceBlocked, match="PRINCIPAL_CAP|MARGIN_OR_LEVERAGE_POLICY_VIOLATION"):
        transport(v).submit(REQUEST)
    assert not v.posts()


@pytest.mark.parametrize(
    "change",
    [
        {"quantity": "2"},
        {"time_in_force": "POST_ONLY"},
        {"reduce_only": 1},
        {"symbol": "ETHUSDT"},
        {"client_order_id": "!"},
        {"client_order_id": "x" * 31},
        {"quantity": "NaN"},
        {"quantity": 0.5},
        {"quantity": "1E+50000"},
        {
            "is_algo": True,
            "order_type": "STOP_MARKET",
            "stop_price": "99",
            "price": None,
            "time_in_force": None,
        },
    ],
)
def test_strict_order(change):
    v = Venue()
    with pytest.raises(SourceBlocked):
        transport(v).submit(replace(REQUEST, **change))
    assert not v.posts()


@pytest.mark.parametrize("tif", ["GTX", "GTC", "IOC", "FOK"])
def test_signed_limit_query_amend_cancel(tif):
    v = Venue()
    t = transport(v)
    request = replace(REQUEST, time_in_force=tif)
    assert t.submit(request).status == TradeOrderState.ACKNOWLEDGED
    assert v.posts()[0]["price"] == "100" and v.posts()[0]["quantity"] == "0.5"
    assert v.posts()[0]["timeInForce"] == tif
    assert t.query(SYMBOL, "entry_1").status == TradeOrderState.ACKNOWLEDGED
    assert t.amend(replace(request, price="99")).status == TradeOrderState.ACKNOWLEDGED
    assert t.cancel(SYMBOL, "entry_1").status == TradeOrderState.CANCELED
    assert [m for m, p, _ in v.calls if p == ORDER] == ["POST", "GET", "GET", "PUT", "DELETE"]


def test_first_fill(tmp_path):
    v = Venue()
    w = worker(tmp_path, v)
    assert w.engine.account_state == AccountState.READY
    ack = w.live.submit(signal())
    assert re.fullmatch("[a-f0-9]{30}", ack.client_order_id)
    v.fill(ack.client_order_id, "0.25", "PARTIALLY_FILLED")
    result = w.live.reconcile()
    assert result.zero_diff and len(result.steps) == 7
    assert w.live.exposure(SYMBOL).protection == "EXCHANGE_PROTECTED"
    assert len(v.posts()) == 2


def lost(v, fault="timeout", *, absent=False, fill=None):
    def fail(cid, row):
        v.post = None
        if absent:
            del v.orders[cid]
        if fill:
            v.fill(cid, *fill)
        if fault == "500":
            return response({"code": -2019}, 503)
        if fault == "disconnect":
            raise ConnectionResetError
        if fault == "tls":
            raise ssl.SSLError
        if fault == "eof":
            raise EOFError
        if fault == "crash":
            raise SimulatedPowerLoss
        raise TimeoutError

    v.post = fail


@pytest.mark.parametrize("fault", ["timeout", "disconnect", "tls", "eof", "500"])
def test_unknown_query_before_retry_found(tmp_path, fault):
    v = Venue()
    w = worker(tmp_path, v)
    lost(v, fault)
    ack = w.live.submit(signal())
    cid = ack.client_order_id
    assert ack.ambiguous and w.engine.orders[cid].state == OrderState.SUBMIT_UNKNOWN
    reserve = w.engine.pending_entry_reservations()
    assert reserve[2] == D(50)
    with pytest.raises(SourceBlocked, match="NEW_RISK_BLOCKED"):
        w.live.submit(signal("second"))
    with pytest.raises(SourceBlocked, match="QUERY_BEFORE_RETRY"):
        w.live.adapter.submit(replace(REQUEST, client_order_id=cid))
    assert w.live.reconcile().zero_diff
    assert w.engine.orders[cid].state == OrderState.ACKNOWLEDGED
    assert w.engine.pending_entry_reservations() == reserve
    assert [p["origClientOrderId"] for m, path, p in v.calls if m == "GET" and path == ORDER] == [
        cid
    ]
    assert w.live.reconcile().zero_diff and len(v.posts()) == 1


@pytest.mark.parametrize("state,qty", [("PARTIALLY_FILLED", "0.20"), ("FILLED", "0.50")])
def test_unknown_adopts_fill_once(tmp_path, state, qty):
    v = Venue()
    w = worker(tmp_path, v)
    lost(v, fill=(qty, state))
    assert w.live.submit(signal()).ambiguous
    assert w.live.reconcile().zero_diff
    assert w.live.reconcile().zero_diff
    assert w.engine.positions[SYMBOL] == D(qty)
    assert len(w.engine.ledger.fill_events) == 1
    assert [x["type"] for x in v.posts()] == ["LIMIT", "STOP_MARKET"]


@pytest.mark.parametrize("code", [-2013, -2011])
def test_confirmed_absent_only_after_settlement(tmp_path, code):
    v = Venue()
    w = worker(tmp_path, v)
    lost(v, absent=True)
    cid = w.live.submit(signal()).client_order_id
    v.lookup = lambda: response({"code": code}, 400)
    with pytest.raises(SourceBlocked, match="SETTLEMENT_PENDING"):
        w.live.reconcile()
    assert w.engine.pending_entry_reservations()[2] == 50
    v.ms += 5100
    assert w.live.reconcile().zero_diff
    assert len([1 for m, p, _ in v.calls if m == "GET" and p == ORDER]) == 3
    assert w.engine.pending_entry_reservations()[2] == 0
    assert w.engine.orders[cid].state == OrderState.REJECTED and len(v.posts()) == 1


def test_ambiguous_query_blocks_new_risk(tmp_path):
    v = Venue()
    w = worker(tmp_path, v)
    lost(v)
    cid = w.live.submit(signal()).client_order_id
    v.lookup = lambda: response({}, 502)
    with pytest.raises(SourceBlocked, match="VENUE_IO_UNKNOWN"):
        w.live.reconcile()
    assert w.engine.account_state == AccountState.RECOVERY_REQUIRED
    assert w.engine.orders[cid].state == OrderState.SUBMIT_UNKNOWN
    assert w.engine.pending_entry_reservations()[2] == 50 and len(v.posts()) == 1


@pytest.mark.parametrize(
    "status,side",
    [
        ("PARTIALLY_FILLED", 1),
        ("CANCELED", 1),
        ("EXPIRED", -1),
        ("CANCELED", -1),
    ],
)
def test_residual_sl_before_tp_measures_ack_gap(tmp_path, status, side):
    v = Venue()
    w = worker(tmp_path, v)
    cid = w.live.submit(signal(side=side)).client_order_id
    v.fill(cid, "0.20", status)
    v.ms += 40
    observed = []

    def verify(rows):
        v.on_readback = None
        v.ms += 7
        observed.append((w.live.exposure(SYMBOL), w.engine.confirmed_protection_qty(SYMBOL)))

    v.on_readback = verify
    tp = replace(
        signal("tp", -side),
        intent_kind=IntentKind.EXIT,
        reduce_only=True,
        order_type=OrderType.LIMIT,
        tif=TimeInForce.GTC,
        target_qty=D(".20"),
        decision_reference_px=D(102 if side > 0 else 98),
    )
    w.live.submit(tp)
    gap, covered = observed[0]
    assert covered == 0 and gap.unprotected_qty == D(".20") and gap.unprotected_since_ms == NOW
    assert gap.unprotected_duration_ms == 47
    assert [p["type"] for p in v.posts()] == ["LIMIT", "STOP_MARKET", "LIMIT"]
    assert v.posts()[1]["reduceOnly"] == "true" and v.posts()[1]["quantity"] == "0.2"
    assert v.posts()[1]["side"] == ("SELL" if side > 0 else "BUY")
    exposure = w.live.exposure(SYMBOL)
    assert exposure.unprotected_qty == 0 and exposure.unprotected_duration_ms == 47
    assert exposure.protection == "EXCHANGE_PROTECTED"
    assert (
        ExecutionReader(w.config.execution_db).read_worker_state()["positions"][0][
            "unprotected_duration_ms"
        ]
        == 47
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("side", "BUY"),
        ("symbol", "ETHUSDT"),
        ("quantity", "0.10"),
        ("reduceOnly", False),
        ("reduceOnly", "false"),
        ("triggerPrice", "98"),
        ("orderType", "TAKE_PROFIT_MARKET"),
        ("clientAlgoId", "another"),
        ("algoStatus", "CANCELED"),
        ("algoId", 9999),
        ("updateTime", NOW + 20000),
    ],
)
def test_ack_no_coverage_on_bad_independent_stop(tmp_path, field, value):
    v = Venue()
    w = worker(tmp_path, v)
    cid = w.live.submit(signal()).client_order_id
    v.fill(cid, "0.25", "PARTIALLY_FILLED")

    def corrupt(rows):
        rows[0][field] = value

    v.on_readback = corrupt
    with pytest.raises(SourceBlocked, match="UNVERIFIED_PROTECTION"):
        w.live.reconcile()
    assert w.engine.account_state == AccountState.RECOVERY_REQUIRED
    assert w.live.exposure(SYMBOL).unprotected_qty == D(".25")
    assert w.engine.confirmed_protection_qty(SYMBOL) == 0
    assert len(v.posts()) == 2


def protected(tmp_path):
    v = Venue()
    w = worker(tmp_path, v)
    cid = w.live.submit(signal()).client_order_id
    v.fill(cid, "0.25", "PARTIALLY_FILLED")
    w.live.reconcile()
    return w, v, cid, v.posts()[-1]["clientAlgoId"]


def test_stop_replacement_after_verified_growth(tmp_path):
    w, v, cid, old = protected(tmp_path)
    v.fill(cid, "0.25", "FILLED")
    assert w.live.reconcile().zero_diff
    new = v.posts()[-1]["clientAlgoId"]
    assert new != old and v.posts()[-1]["quantity"] == "0.5"
    start = next(
        i for i, (m, _, p) in enumerate(v.calls) if m == "POST" and p.get("clientAlgoId") == new
    )
    end = next(
        i for i, (m, _, p) in enumerate(v.calls) if m == "DELETE" and p.get("clientAlgoId") == old
    )
    assert any(p == OPEN_ALGO_ORDERS for _, p, _ in v.calls[start + 1 : end])
    assert v.orders[old]["algoStatus"] == "CANCELED"
    assert w.live.exposure(SYMBOL).unprotected_qty == 0


def test_stop_replacement_missing_never_cancels_old(tmp_path):
    w, v, _, old = protected(tmp_path)

    def hide(rows):
        rows[:] = [r for r in rows if r["clientAlgoId"] == old]

    v.on_readback = hide
    ack = w.live.replace_stop(old)
    assert ack.ambiguous
    assert v.orders[old]["algoStatus"] == "NEW"
    assert not any(m == "DELETE" for m, _, _ in v.calls)
    assert w.engine.account_state == AccountState.RECOVERY_REQUIRED
    with pytest.raises(SourceBlocked):
        w.live.adapter.cancel(SYMBOL, old, is_algo=True)


def test_lost_algo_ack_query_only(tmp_path):
    v = Venue()
    w = worker(tmp_path, v)
    cid = w.live.submit(signal()).client_order_id
    v.fill(cid, "0.50", "FILLED")
    lost(v)
    with pytest.raises(SourceBlocked, match="UNVERIFIED_PROTECTION"):
        w.live.reconcile()
    assert w.engine.confirmed_protection_qty(SYMBOL) == 0
    assert w.live.reconcile().zero_diff
    assert [p for m, path, p in v.calls if m == "GET" and path == ALGO_ORDER] == [
        {"clientAlgoId": v.posts()[1]["clientAlgoId"]}
    ]
    assert len(v.posts()) == 2


@pytest.mark.parametrize("immediate_trigger", [False, True])
def test_crash_after_fill_before_sl_restart_exec08(tmp_path, immediate_trigger):
    v = Venue()
    w = worker(tmp_path, v)
    lost(v, "crash", fill=("0.50", "FILLED"))
    with pytest.raises(SimulatedPowerLoss):
        w.live.submit(signal())
    assert v.pos == D(".5") and len(v.orders) == 1
    ledger = w.store.load_ledger()
    assert not ledger.fill_events and len(ledger.intent_events) == 1
    assert ledger.order_events[-1].event_type == "SUBMIT_SENT"
    del w
    v.calls.clear()
    v.ms += 127
    if immediate_trigger:
        v.stop_error = -2021
    restarted = worker(tmp_path, v)
    assert {
        ACCOUNT,
        BALANCE,
        POSITION_RISK,
        OPEN_ORDERS,
        OPEN_ALGO_ORDERS,
        USER_TRADES,
        INCOME,
    } <= {p for m, p, _ in v.calls if m == "GET"}
    gap = next(x for x in restarted.live.audit if x["protection"] == "UNPROTECTED")
    assert gap["state"] == "RECOVERY_REQUIRED" and D(gap["unprotected_qty"]) == D(".5")
    assert any(
        x["state"] == "REDUCE_ONLY" and x["protection"] == "UNPROTECTED"
        for x in restarted.live.audit
    )
    assert gap["unprotected_duration_ms"] == 127
    assert v.posts()[0]["type"] == "STOP_MARKET" and v.posts()[0]["reduceOnly"] == "true"
    if immediate_trigger:
        assert v.posts()[1]["type"] == "MARKET" and v.posts()[1]["reduceOnly"] == "true"
        assert not v.pos and restarted.live.exposure(SYMBOL).protection == "FLAT"
    else:
        assert (
            len(v.posts()) == 1
            and restarted.live.exposure(SYMBOL).protection == "EXCHANGE_PROTECTED"
        )
    result = restarted.recover_on_restart()
    assert len(result.steps) == 7 and result.zero_diff
    assert all(step.passed for step in result.steps)
    assert restarted.engine.verify_ledger_conservation(now_ns=v.ms * 10**6).conserved
    assert len(restarted.engine.ledger.fill_events) == 1 + int(immediate_trigger)


@pytest.mark.parametrize("failure", ["age", "regression", "future"])
def test_stale_snapshot_never_ready(tmp_path, failure):
    v = Venue()
    w = worker(tmp_path, v)
    if failure == "age":
        v.ms += 12000
        v.age = 11000
    elif failure == "regression":
        v.stamp = NOW - 1
    else:
        v.stamp = NOW + 1000
    with pytest.raises(SourceBlocked, match="STALE_RECONCILIATION_SNAPSHOT"):
        w.live.reconcile()
    assert w.engine.account_state == AccountState.RECOVERY_REQUIRED
    with pytest.raises(SourceBlocked):
        w.live.submit(signal())
    assert not v.posts()


def test_cancel_pending_reservation_survives_restart(tmp_path):
    v = Venue()
    w = worker(tmp_path, v)
    cid = w.live.submit(signal()).client_order_id
    reserve = w.engine.pending_entry_reservations()
    v.delete = lambda: response({"code": -2011}, 400)
    assert w.live.cancel(cid).ambiguous
    for current in (w, worker(tmp_path, v)):
        assert current.engine.orders[cid].state == OrderState.CANCEL_PENDING
        assert current.engine.pending_entry_reservations() == reserve
        assert current.engine.account_state == AccountState.RECOVERY_REQUIRED
    v.orders[cid]["status"] = "CANCELED"
    assert current.live.reconcile().zero_diff
    assert current.engine.pending_entry_reservations()[2] == 0


@pytest.mark.parametrize("status,code", [(429, "RATE_LIMITED"), (418, "IP_BANNED")])
def test_rate_cooldown(tmp_path, status, code):
    v = Venue()
    t = transport(v)
    v.post = lambda *_: response({}, status, **{"Retry-After": "7"})
    assert t.submit(REQUEST).error_code == code
    n = len(v.calls)
    v.ms += 6999
    with pytest.raises(SourceBlocked, match="COOLDOWN"):
        t.submit(replace(REQUEST, client_order_id="next"))
    assert len(v.calls) == n
    v.ms += 1
    assert t.live.sync().lower_ms == v.ms - 1


@pytest.mark.parametrize(
    "code,reason",
    [
        (-1021, "TIMESTAMP_DRIFT"),
        (-5022, "GTX_POST_ONLY_REJECTED"),
        (-2019, "INSUFFICIENT_MARGIN"),
    ],
)
def test_deterministic_reject_resync(tmp_path, code, reason):
    v = Venue()
    w = worker(tmp_path, v)

    def reject(cid, row):
        del v.orders[cid]
        return response({"code": code}, 400)

    v.post = reject
    before = sum(p == TIME for _, p, _ in v.calls)
    ack = w.live.submit(signal())
    assert ack.status == TradeOrderState.REJECTED and ack.error_code == reason
    assert sum(p == TIME for _, p, _ in v.calls) - before == 2 + int(code == -1021)
    assert w.engine.pending_entry_reservations()[2] == 0 and len(v.posts()) == 1


def test_kill_switch_sticky_until_confirmed_disarm(tmp_path):
    v = Venue()
    w = worker(tmp_path, v)
    w.live.kill_switch()
    w = worker(tmp_path, v)
    assert w.engine.account_state == AccountState.HALTED and not w.live.reconcile().zero_diff
    with pytest.raises(SourceBlocked, match="OWNER_DISARM_REQUIRED"):
        w.live.disarm()
    with pytest.raises(SourceBlocked):
        w.live.submit(signal())
    assert w.live.disarm(owner_confirmed=True).zero_diff
    assert worker(tmp_path, v).engine.account_state == AccountState.READY


def test_nonconservation_sticky_even_after_manual_disarm(tmp_path):
    v = Venue()
    w = worker(tmp_path, v)
    v.wallet -= D("0.00000001")
    assert not w.live.reconcile().zero_diff
    v.wallet = D(400)
    w = worker(tmp_path, v)
    assert not w.live.disarm(owner_confirmed=True).zero_diff
    assert w.engine.account_state == AccountState.HALTED


def test_no_secret_in_exception_repr_log_or_audit(tmp_path, caplog):
    v = Venue()
    w = worker(tmp_path, v)

    def leak(*args):
        raise OSError(CREDS.api_key + CREDS.api_secret + v.requests[-1].query)

    v.post = v.lookup = leak
    ack = w.live.submit(signal())
    with pytest.raises(SourceBlocked) as err:
        w.live.reconcile()
    assert err.value.__context__ is None
    output = repr((err.value, ack, CREDS, w.live.adapter, v.requests, w.engine.ledger.order_events))
    output += json.dumps(w.live.audit) + caplog.text
    assert all(
        secret not in output
        for secret in [CREDS.api_key, CREDS.api_secret, "signature=", *v.signatures]
    )


def test_cancel_residual_retained_until_verified(tmp_path):
    v = Venue()
    w = worker(tmp_path, v)
    cid = w.live.submit(signal()).client_order_id
    v.fill(cid, "0.2", "PARTIALLY_FILLED")
    v.on_readback = lambda rows: rows.clear()
    with pytest.raises(SourceBlocked, match="UNVERIFIED_PROTECTION"):
        w.live.cancel(cid)
    assert w.engine.orders[cid].state == OrderState.CANCEL_PENDING
    assert w.engine.pending_entry_reservations()[2] == 30
    assert w.live.exposure(SYMBOL).unprotected_qty == D(".2")
    v.on_readback = None
    v.ms += 120
    restarted = worker(tmp_path, v)
    assert restarted.engine.orders[cid].state == OrderState.CANCELED
    assert restarted.engine.pending_entry_reservations()[2] == 0
    assert restarted.live.exposure(SYMBOL).unprotected_duration_ms == 120
    assert len(v.posts()) == 2


def test_delayed_trade_history_preserves_gap_and_blocks_risk(tmp_path):
    v = Venue()
    w = worker(tmp_path, v)
    cid = w.live.submit(signal()).client_order_id
    v.fill(cid, "0.3", "PARTIALLY_FILLED")
    trade = v.trades.pop()
    with pytest.raises(SourceBlocked, match="INCOMPLETE_TRADE_HISTORY"):
        w.live.reconcile()
    assert w.live.exposure(SYMBOL).unprotected_qty == D("0.3")
    assert w.engine.account_state == AccountState.RECOVERY_REQUIRED
    v.trades.append(trade)
    v.ms += 29
    assert w.live.reconcile().zero_diff
    assert w.live.exposure(SYMBOL).unprotected_duration_ms == 29


def test_triggered_stop_child_fill_conserved(tmp_path):
    w, v, _, stop = protected(tmp_path)
    v.orders[stop].update(algoStatus="FINISHED", actualOrderId="900", actualQty="0.25")
    v.pos = D(0)
    v.wallet -= D(".005")
    v.trades.append({**v.trades[0], "id": 2, "orderId": 900, "side": "SELL", "maker": False})
    assert w.live.reconcile().zero_diff
    assert w.engine.orders[stop].state == OrderState.FILLED
    assert w.live.exposure(SYMBOL).protection == "FLAT"
    assert w.engine.total_fees_usdt == D("0.01")


def test_verified_funding_idempotent_across_restart(tmp_path):
    v = Venue()
    w = worker(tmp_path, v)
    cid = w.live.submit(signal()).client_order_id
    v.fill(cid, "0.50", "FILLED")
    w.live.reconcile()
    v.ms += 60
    v.wallet -= D(".005")
    v.income.append(
        {
            "symbol": SYMBOL,
            "incomeType": "FUNDING_FEE",
            "asset": "USDT",
            "income": "-0.005",
            "time": v.ms,
            "tranId": "88",
        }
    )
    with pytest.raises(SourceBlocked, match="FUNDING_CONTEXT_REQUIRED"):
        w.live.reconcile()

    def record(sid):
        return ObservedFundingRecord(
            sid, SYMBOL, v.ms * 10**6, D(".50"), D(".0001"), D(100), v.ms * 10**6, D("-.005")
        )

    w = worker(tmp_path, v, funding_record=record)
    assert w.recover_on_restart().zero_diff
    assert len(w.engine.ledger.funding_events) == 1
    assert w.engine.total_funding_usdt == D("-.005") and w.engine.total_fees_usdt == D(".01")


def test_pre_submit_sqlite_quarantine_prevents_dispatch(tmp_path, monkeypatch):
    v = Venue()
    w = worker(tmp_path, v)
    original = w.store.commit_atomic

    def fail(**kwargs):
        if kwargs["ledger"].order_events:
            raise OSError("simulated lost disk")
        return original(**kwargs)

    monkeypatch.setattr(w.store, "commit_atomic", fail)
    with pytest.raises(OSError):
        w.live.submit(signal())
    assert not v.posts() and w.persistence_uncertain
    assert not w.store.load_ledger().order_events
    assert w.recover_on_restart().zero_diff and not w.persistence_uncertain


def test_invalid_order_query_identity_cannot_adopt(tmp_path):
    v = Venue()
    w = worker(tmp_path, v)
    lost(v)
    cid = w.live.submit(signal()).client_order_id
    v.lookup = lambda: response({**v.orders[cid], "clientOrderId": "impostor"})
    with pytest.raises(SourceBlocked):
        w.live.reconcile()
    assert w.engine.orders[cid].state == OrderState.SUBMIT_UNKNOWN
    assert w.engine.pending_entry_reservations()[2] == 50


def test_stop_double_failure_sticky_halt(tmp_path):
    v = Venue()
    w = worker(tmp_path, v)
    cid = w.live.submit(signal()).client_order_id
    v.fill(cid, "0.50", "FILLED")
    v.stop_error = -2021

    def reject(cid, row):
        del v.orders[cid]
        return response({"code": -2019}, 400)

    v.post = reject
    result = w.live.reconcile()
    assert result.final_account_state == AccountState.HALTED
    assert "UNCONFIRMABLE_RESIDUAL" in w.engine.sticky_halt_reasons
    assert len(v.posts()) == 3
    assert worker(tmp_path, v).engine.account_state == AccountState.HALTED


def test_emergency_flatten_ack_does_not_duplicate_or_mark_flat(tmp_path):
    v = Venue()
    w = worker(tmp_path, v)
    cid = w.live.submit(signal()).client_order_id
    v.fill(cid, "0.50", "FILLED")
    v.stop_error = -2021
    v.post = lambda cid, row: response(row)
    assert not w.live.reconcile().zero_diff
    assert not w.live.reconcile().zero_diff
    assert len(v.posts()) == 3 and v.posts()[-1]["reduceOnly"] == "true"
    assert w.live.exposure(SYMBOL).unprotected_qty == D("0.50")
    restarted = worker(tmp_path, v)
    assert restarted.engine.account_state == AccountState.REDUCE_ONLY
    assert len(v.posts()) == 3
    v.fill(v.posts()[-1]["newClientOrderId"], "0.50", "FILLED")
    assert restarted.live.reconcile().zero_diff
    assert restarted.live.exposure(SYMBOL).protection == "FLAT"


# ---------------------------------------------------------------------------
# E-BRIDGE M2 Pre-J4 Remediation & Pure-Stdlib HTTPS LiveOpener Tests
# ---------------------------------------------------------------------------


def test_p1_stageb_01_trailing_stop_tighten_long_and_short(tmp_path):
    # Long position: @99 -> @99.5 tighten via direct adapter + cancel old @99
    v_direct = Venue()
    w_direct = worker(tmp_path / "long_direct", v_direct)
    ack = w_direct.live.submit(signal("p1_long_direct", 1))
    v_direct.fill(ack.client_order_id, "0.50", "FILLED")
    assert w_direct.live.reconcile().zero_diff
    old_stop = w_direct.engine.active_protection_by_symbol[SYMBOL][-1]
    assert w_direct.engine.position_stop_px[SYMBOL] == D("99")
    tight = TradeOrderRequestV1(
        "tight_sl_995",
        SYMBOL,
        "SELL",
        "BOTH",
        "STOP_MARKET",
        D("0.50"),
        stop_price=D("99.5"),
        reduce_only=True,
        is_algo=True,
    )
    assert w_direct.live.adapter.submit(tight).status == TradeOrderState.ACKNOWLEDGED
    cancel_ack = w_direct.live.adapter.cancel(SYMBOL, old_stop, is_algo=True)
    assert cancel_ack.status == TradeOrderState.CANCELED
    assert v_direct.orders[old_stop]["algoStatus"] == "CANCELED"

    # Long position: @99 -> @99.5 via LiveExecutionSupervisor.replace_stop(..., new_stop_px=...)
    v_long = Venue()
    w_long = worker(tmp_path / "long_sup", v_long)
    ack_l = w_long.live.submit(signal("p1_long_sup", 1))
    v_long.fill(ack_l.client_order_id, "0.25", "PARTIALLY_FILLED")
    assert w_long.live.reconcile().zero_diff
    old_l = w_long.engine.active_protection_by_symbol[SYMBOL][-1]
    rep_ack = w_long.live.replace_stop(old_l, new_stop_px=D("99.5"))
    assert rep_ack.status == TradeOrderState.ACKNOWLEDGED
    assert v_long.orders[old_l]["algoStatus"] == "CANCELED"
    new_l = w_long.engine.active_protection_by_symbol[SYMBOL][-1]
    assert new_l != old_l and w_long.engine.orders[new_l].stop_px == D("99.5")
    assert w_long.live.reconcile().zero_diff
    assert w_long.live.exposure(SYMBOL).protection == "EXCHANGE_PROTECTED"
    # Subsequent growth fill preserves tightened @99.5 (never loosens back to @99)
    v_long.fill(ack_l.client_order_id, "0.25", "FILLED")
    assert w_long.live.reconcile().zero_diff
    grown_l = w_long.engine.active_protection_by_symbol[SYMBOL][-1]
    assert w_long.engine.orders[grown_l].stop_px == D("99.5")
    assert w_long.engine.orders[grown_l].original_qty == D("0.50")

    # Short position: @101 -> @100.5 tighten via replace_stop(..., new_stop_px=...)
    v_short = Venue()
    w_short = worker(tmp_path / "short_sup", v_short)
    ack_s = w_short.live.submit(signal("p1_short_sup", -1))
    v_short.fill(ack_s.client_order_id, "0.50", "FILLED")
    assert w_short.live.reconcile().zero_diff
    old_s = w_short.engine.active_protection_by_symbol[SYMBOL][-1]
    assert w_short.engine.position_stop_px[SYMBOL] == D("101")
    rep_s = w_short.live.replace_stop(old_s, new_stop_px=D("100.5"))
    assert rep_s.status == TradeOrderState.ACKNOWLEDGED
    assert v_short.orders[old_s]["algoStatus"] == "CANCELED"
    new_s = w_short.engine.active_protection_by_symbol[SYMBOL][-1]
    assert new_s != old_s and w_short.engine.orders[new_s].stop_px == D("100.5")
    assert w_short.live.reconcile().zero_diff
    assert w_short.live.exposure(SYMBOL).protection == "EXCHANGE_PROTECTED"


def test_p1_stageb_01_stop_loosening_fails_closed(tmp_path):
    # Long position: loosening @99 -> @98.5 fails closed in both supervisor and adapter
    v_long = Venue()
    w_long = worker(tmp_path / "loose_long", v_long)
    ack_l = w_long.live.submit(signal("p1_loose_l", 1))
    v_long.fill(ack_l.client_order_id, "0.50", "FILLED")
    assert w_long.live.reconcile().zero_diff
    old_l = w_long.engine.active_protection_by_symbol[SYMBOL][-1]
    with pytest.raises(SourceBlocked, match="UNVERIFIED_REPLACEMENT"):
        w_long.live.replace_stop(old_l, new_stop_px=D("98.5"))
    loose_req = TradeOrderRequestV1(
        "loose_sl_985",
        SYMBOL,
        "SELL",
        "BOTH",
        "STOP_MARKET",
        D("0.50"),
        stop_price=D("98.5"),
        reduce_only=True,
        is_algo=True,
    )
    assert w_long.live.adapter.submit(loose_req).status == TradeOrderState.ACKNOWLEDGED
    with pytest.raises(SourceBlocked, match="UNVERIFIED_REPLACEMENT"):
        w_long.live.adapter.cancel(SYMBOL, old_l, is_algo=True)
    assert v_long.orders[old_l]["algoStatus"] == "NEW"

    # Long position tightened to @99.5 cannot later loosen back to @99.2
    v_ratchet = Venue()
    w_ratchet = worker(tmp_path / "ratchet_long", v_ratchet)
    ack_r = w_ratchet.live.submit(signal("p1_ratchet", 1))
    v_ratchet.fill(ack_r.client_order_id, "0.50", "FILLED")
    assert w_ratchet.live.reconcile().zero_diff
    s0 = w_ratchet.engine.active_protection_by_symbol[SYMBOL][-1]
    assert w_ratchet.live.replace_stop(s0, new_stop_px=D("99.5")).status == TradeOrderState.ACKNOWLEDGED
    s1 = w_ratchet.engine.active_protection_by_symbol[SYMBOL][-1]
    with pytest.raises(SourceBlocked, match="UNVERIFIED_REPLACEMENT"):
        w_ratchet.live.replace_stop(s1, new_stop_px=D("99.2"))
    assert v_ratchet.orders[s1]["algoStatus"] == "NEW"

    # Short position: loosening @101 -> @101.5 fails closed in both supervisor and adapter
    v_short = Venue()
    w_short = worker(tmp_path / "loose_short", v_short)
    ack_s = w_short.live.submit(signal("p1_loose_s", -1))
    v_short.fill(ack_s.client_order_id, "0.50", "FILLED")
    assert w_short.live.reconcile().zero_diff
    old_s = w_short.engine.active_protection_by_symbol[SYMBOL][-1]
    with pytest.raises(SourceBlocked, match="UNVERIFIED_REPLACEMENT"):
        w_short.live.replace_stop(old_s, new_stop_px=D("101.5"))
    loose_s = TradeOrderRequestV1(
        "loose_sl_1015",
        SYMBOL,
        "BUY",
        "BOTH",
        "STOP_MARKET",
        D("0.50"),
        stop_price=D("101.5"),
        reduce_only=True,
        is_algo=True,
    )
    assert w_short.live.adapter.submit(loose_s).status == TradeOrderState.ACKNOWLEDGED
    with pytest.raises(SourceBlocked, match="UNVERIFIED_REPLACEMENT"):
        w_short.live.adapter.cancel(SYMBOL, old_s, is_algo=True)
    assert v_short.orders[old_s]["algoStatus"] == "NEW"


class _RoundedEntryVenue(Venue):
    """Reproduces Binance USD-M 8dp positionRisk.entryPrice rounding on multi-fill entries."""

    def __init__(self):
        super().__init__()
        self.entry_px = D("0")

    def fill_at(self, cid, qty_s, px_s, status, *, realized_pnl=None):
        row = self.orders[cid]
        q, p = D(qty_s), D(px_s)
        delta = q if row["side"] == "BUY" else -q
        old_pos = self.pos
        new_pos = old_pos + delta
        if old_pos == 0 or (old_pos > 0) == (delta > 0):
            self.entry_px = (abs(old_pos) * self.entry_px + q * p) / abs(new_pos)
        elif new_pos == 0:
            self.entry_px = D("0")
        self.pos = new_pos
        row["executedQty"] = str(D(row["executedQty"]) + q)
        row.update(
            status=status,
            avgPrice=str(self.entry_px.quantize(D("0.00000001"))) if self.entry_px else px_s,
            updateTime=self.ms,
        )
        fee = q * p * D("0.0002")
        self.wallet -= fee
        trade = {
            "id": len(self.trades) + 1,
            "symbol": SYMBOL,
            "orderId": row["orderId"],
            "time": self.ms,
            "qty": qty_s,
            "price": px_s,
            "maker": True,
            "side": row["side"],
            "commissionAsset": "USDT",
            "commission": str(fee),
        }
        if realized_pnl is not None:
            rpnl = D(realized_pnl)
            self.wallet += rpnl
            trade["realizedPnl"] = str(rpnl)
        self.trades.append(trade)

    def __call__(self, req):
        if req.path == POSITION_RISK:
            ep = self.entry_px.quantize(D("0.00000001")) if self.pos else D("100")
            return response(
                [
                    {
                        "symbol": SYMBOL,
                        "positionSide": "BOTH",
                        "marginType": self.margin,
                        "leverage": self.leverage,
                        "positionAmt": str(self.pos),
                        "markPrice": "100",
                        "entryPrice": str(ep),
                    }
                ]
            )
        return super().__call__(req)


def test_p1_stageb_02_non_terminating_8dp_entry_price_reconciles_exact(tmp_path):
    # Probe 4: 0.10@100 + 0.20@101 -> exact avg 100.6666666..., venue 8dp "100.66666667"
    v = _RoundedEntryVenue()
    w = worker(tmp_path / "long_8dp", v)
    ack = w.live.submit(signal("p4_long", 1))
    v.fill_at(ack.client_order_id, "0.10", "100", "PARTIALLY_FILLED")
    v.fill_at(ack.client_order_id, "0.20", "101", "PARTIALLY_FILLED")
    assert v.entry_px.quantize(D("0.00000001")) == D("100.66666667")
    res = w.live.reconcile()
    assert res.zero_diff is True
    assert res.reconciliation_event.cash_diff == D("0")
    assert w.engine.account_state == AccountState.READY
    assert "RECONCILE_CASH_OR_FEE_NON_CONSERVATION" not in w.engine.sticky_halt_reasons

    # Partial reduce with explicit realizedPnl also conserves cash exactly
    tp = replace(
        signal("p4_tp", -1),
        intent_kind=IntentKind.EXIT,
        reduce_only=True,
        order_type=OrderType.LIMIT,
        tif=TimeInForce.GTC,
        target_qty=D("0.15"),
        decision_reference_px=D("105"),
    )
    tp_ack = w.live.submit(tp)
    v.fill_at(tp_ack.client_order_id, "0.15", "105", "FILLED", realized_pnl="0.65")
    res_tp = w.live.reconcile()
    assert res_tp.zero_diff is True
    assert res_tp.reconciliation_event.cash_diff == D("0")

    # Short non-terminating avg entry (SELL 0.10@100 + SELL 0.20@101)
    vs = _RoundedEntryVenue()
    ws = worker(tmp_path / "short_8dp", vs)
    acks = ws.live.submit(signal("p4_short", -1))
    vs.fill_at(acks.client_order_id, "0.10", "100", "PARTIALLY_FILLED")
    vs.fill_at(acks.client_order_id, "0.20", "101", "PARTIALLY_FILLED")
    res_s = ws.live.reconcile()
    assert res_s.zero_diff is True
    assert res_s.reconciliation_event.cash_diff == D("0")
    assert ws.engine.account_state == AccountState.READY


def test_p1_stageb_02_genuine_cash_or_fee_leak_still_halts(tmp_path):
    v = _RoundedEntryVenue()
    w = worker(tmp_path, v)
    ack = w.live.submit(signal("p4_leak", 1))
    v.fill_at(ack.client_order_id, "0.10", "100", "PARTIALLY_FILLED")
    v.fill_at(ack.client_order_id, "0.20", "101", "PARTIALLY_FILLED")
    # Introduce a real 1e-8 USDT wallet leak (must NOT be masked!)
    v.wallet -= D("0.00000001")
    res = w.live.reconcile()
    assert res.zero_diff is False
    assert res.reconciliation_event.cash_diff == D("0.00000001")
    assert w.engine.account_state == AccountState.HALTED
    assert "RECONCILE_CASH_OR_FEE_NON_CONSERVATION" in w.engine.sticky_halt_reasons
    assert w.live.disarm(owner_confirmed=True).zero_diff is False
    assert w.engine.account_state == AccountState.HALTED


def test_p2_stageb_04_kill_switch_attempts_all_open_entries_on_partial_failure(tmp_path):
    class TwoSymVenue(Venue):
        def __call__(self, req):
            if req.path == POSITION_RISK:
                return response(
                    [
                        {
                            "symbol": "SOLUSDT",
                            "positionSide": "BOTH",
                            "marginType": "isolated",
                            "leverage": "3",
                            "positionAmt": "0",
                            "markPrice": "100",
                            "entryPrice": "100",
                        },
                        {
                            "symbol": "ETHUSDT",
                            "positionSide": "BOTH",
                            "marginType": "isolated",
                            "leverage": "3",
                            "positionAmt": "0",
                            "markPrice": "100",
                            "entryPrice": "100",
                        },
                    ]
                )
            r = super().__call__(req)
            if req.method == "POST" and "symbol=ETHUSDT" in req.query:
                b = json.loads(r.body)
                b["symbol"] = "ETHUSDT"
                self.orders[b["clientOrderId"]]["symbol"] = "ETHUSDT"
                return response(b)
            return r

    v2 = TwoSymVenue()
    caps = LiveRiskCaps(D("500"), D("500"), 3, frozenset({"SOLUSDT", "ETHUSDT"}))
    t2 = transport(v2, risk_caps=caps)
    filters = {
        "SOLUSDT": replace(
            PINNED_PROXY_TERMINAL_FILTERS["SOLUSDT"],
            tick_size=D("0.1"),
            lot_step=D("0.01"),
            min_qty=D("0.01"),
            min_notional=D("5"),
        ),
        "ETHUSDT": replace(
            PINNED_PROXY_TERMINAL_FILTERS["ETHUSDT"],
            tick_size=D("0.1"),
            lot_step=D("0.01"),
            min_qty=D("0.01"),
            min_notional=D("5"),
        ),
    }
    w2 = ExecutionWorker(
        StageBWorkerConfig(tmp_path / "exec2.sqlite", "p3", LIVE),
        live_adapter=t2.live,
        initial_cash=D("400"),
        filters=filters,
    )
    s1 = signal("p3_sol", 1)
    s2 = replace(s1, signal_id="p3_eth", symbol="ETHUSDT")
    ack1 = w2.live.submit(s1)
    ack2 = w2.live.submit(s2)

    orig_cancel = t2.live.cancel
    calls = []

    def flaky(sym, cid, **kw):
        calls.append((sym, cid))
        if len(calls) == 1:
            raise SourceBlocked("VENUE_COOLDOWN")
        return orig_cancel(sym, cid, **kw)

    t2.live.cancel = flaky
    summary = w2.live.kill_switch()

    assert summary["halted"] is True
    assert len(calls) == 2
    assert set(summary["attempted"]) == {ack1.client_order_id, ack2.client_order_id}
    assert summary["canceled"] == (ack2.client_order_id,)
    assert summary["failed"] == {ack1.client_order_id: "VENUE_COOLDOWN"}
    assert w2.engine.account_state == AccountState.HALTED
    assert "MANUAL_KILL_SWITCH" in w2.engine.sticky_halt_reasons
    assert v2.orders[ack2.client_order_id]["status"] == "CANCELED"


def test_p2_stageb_03_algo_transient_states_and_finished_fail_closed(tmp_path):
    base_row = {
        "clientAlgoId": "sl_1",
        "algoId": "101",
        "symbol": SYMBOL,
        "quantity": "0.5",
        "orderType": "STOP_MARKET",
        "reduceOnly": True,
        "side": "SELL",
        "positionSide": "BOTH",
        "triggerPrice": "95",
        "updateTime": NOW + 1000,
    }
    for st in ("TRIGGERING", "TRIGGERED"):
        ack = _ack({**base_row, "algoStatus": st}, True)
        assert ack.status == TradeOrderState.UNKNOWN
        assert ack.ambiguous is True
        assert ack.error_code == f"ALGO_{st}"
        # Non-algo orders must NOT accept algo transient states
        with pytest.raises(SourceBlocked, match="INVALID_VENUE_RESPONSE"):
            _ack({**base_row, "clientOrderId": "ord_1", "orderId": "101", "status": st}, False)

    # FINISHED without actualOrderId / actualQty still fails closed
    with pytest.raises(SourceBlocked, match="INVALID_VENUE_RESPONSE"):
        _ack({**base_row, "algoStatus": "FINISHED"}, True)
    with pytest.raises(SourceBlocked, match="INVALID_VENUE_RESPONSE"):
        _ack({**base_row, "algoStatus": "FINISHED", "actualOrderId": "900"}, True)

    # End-to-end reconcile while stop is TRIGGERING -> TRIGGERED -> FINISHED
    w, v, _, stop = protected(tmp_path)
    posts_before = len(v.posts())
    for st in ("TRIGGERING", "TRIGGERED"):
        v.orders[stop]["algoStatus"] = st
        q_ack = w.live.adapter.query(SYMBOL, stop, is_algo=True)
        assert q_ack.status == TradeOrderState.UNKNOWN
        assert q_ack.ambiguous is True
        assert q_ack.error_code == f"ALGO_{st}"
        with pytest.raises(SourceBlocked, match=f"^ALGO_{st}$"):
            w.live.reconcile()
        assert w.engine.account_state == AccountState.RECOVERY_REQUIRED
        assert not w.engine.sticky_halt_reasons
        assert len(v.posts()) == posts_before

    # Once Binance finalizes FINISHED with actualOrderId/actualQty + child fill, reconcile clears
    v.orders[stop].update(algoStatus="FINISHED", actualOrderId="901", actualQty="0.25")
    v.pos = D(0)
    v.wallet -= D(".005")
    v.trades.append({**v.trades[0], "id": 2, "orderId": 901, "side": "SELL", "maker": False})
    assert w.live.reconcile().zero_diff is True
    assert w.engine.orders[stop].state == OrderState.FILLED
    assert w.live.exposure(SYMBOL).protection == "FLAT"


def test_https_live_opener_default_locks_and_origin_allowlist():
    # Default construction is hard-locked
    with pytest.raises(SourceBlocked, match="TRADE_DISABLED"):
        HttpsLiveOpener()
    with pytest.raises(SourceBlocked, match="TRADE_DISABLED"):
        HttpsLiveOpener(mode=TradeMode.SIMULATION, live_opt_in=True)
    with pytest.raises(SourceBlocked, match="TRADE_LIVE_OPT_IN_REQUIRED"):
        HttpsLiveOpener(mode=LIVE, live_opt_in=False)
    with pytest.raises(SourceBlocked, match="TRADE_LIVE_CREDENTIALS_REQUIRED"):
        HttpsLiveOpener(
            mode=LIVE,
            live_opt_in=True,
            trade_credentials=TradeCredentials("NOT_CONFIGURED", "secret"),
        )
    with pytest.raises(SourceBlocked, match="TRADE_LIVE_CREDENTIALS_REQUIRED"):
        HttpsLiveOpener(
            mode=LIVE,
            live_opt_in=True,
            trade_credentials=TradeCredentials("key", "NOT_CONFIGURED"),
        )

    # Host allowlist + port + TLS + redirect + timeout enforcement
    assert ALLOWED_LIVE_HOSTS == frozenset({HOST, TESTNET_HOST})
    for bad_kwargs in (
        {"host": "localhost"},
        {"host": "127.0.0.1"},
        {"host": "api.binance.com"},
        {"host": "evil.example"},
        {"host": "fapi.binance.com.evil.com"},
        {"port": 80},
        {"verify_tls": False},
        {"follow_redirects": True},
        {"timeout_ms": 0},
        {"timeout_ms": -1},
        {"timeout_ms": 30_001},
        {"timeout_ms": 1.5},
    ):
        with pytest.raises(SourceBlocked):
            HttpsLiveOpener(mode=LIVE, live_opt_in=True, **bad_kwargs)

    # Weak SSL contexts are refused
    weak_ctx = ssl.create_default_context()
    weak_ctx.check_hostname = False
    weak_ctx.verify_mode = ssl.CERT_NONE
    with pytest.raises(SourceBlocked, match="TRADE_TLS_POLICY_VIOLATION"):
        HttpsLiveOpener(mode=LIVE, live_opt_in=True, ssl_context=weak_ctx)

    # Valid mainnet and testnet openers construct with hardened TLS and no HTTP/File handlers
    for allowed_host in (HOST, TESTNET_HOST):
        op = HttpsLiveOpener(mode=LIVE, live_opt_in=True, host=allowed_host, trade_credentials=CREDS)
        assert op.host == allowed_host and op.port == 443
        assert op.verify_tls is True and op.follow_redirects is False
        assert op._ssl_context.verify_mode == ssl.CERT_REQUIRED
        assert op._ssl_context.check_hostname is True
        assert op._ssl_context.minimum_version >= ssl.TLSVersion.TLSv1_2
        handler_types = {type(h) for h in op._url_opener.handlers}
        assert urllib.request.HTTPSHandler in handler_types
        assert urllib.request.HTTPHandler not in handler_types
        assert urllib.request.FileHandler not in handler_types
        assert CREDS.api_key not in repr(op) and CREDS.api_secret not in repr(op)
        assert CREDS.api_key not in str(op) and CREDS.api_secret not in str(op)


def test_https_live_opener_offline_mock_hmac_redaction_and_errors(caplog):
    seen: list[tuple[str, str, dict[str, str], float | None]] = []
    mode_state = {"behavior": "ok"}

    def _mock_resp(payload: bytes, hdrs: Message, url: str, code: int, msg: str = "OK"):
        resp = urllib.response.addinfourl(io.BytesIO(payload), hdrs, url, code=code)
        resp.msg = msg
        return resp

    class _MockHttpsHandler(urllib.request.BaseHandler):
        def https_open(self, req: urllib.request.Request):
            headers = {k.lower(): v for k, v in req.header_items()}
            seen.append((req.get_method(), req.full_url, headers, getattr(req, "timeout", None)))
            behavior = mode_state["behavior"]
            if behavior == "redirect":
                hdrs = Message()
                hdrs["Location"] = "https://evil.example/steal"
                return _mock_resp(b"", hdrs, req.full_url, code=302, msg="Found")
            if behavior == "http_400":
                hdrs = Message()
                hdrs["Content-Type"] = "application/json"
                raise urllib.error.HTTPError(
                    req.full_url, 400, "Bad Request", hdrs, io.BytesIO(b'{"code":-2013}')
                )
            if behavior == "http_429":
                hdrs = Message()
                hdrs["Retry-After"] = "5"
                raise urllib.error.HTTPError(
                    req.full_url, 429, "Too Many Requests", hdrs, io.BytesIO(b"{}")
                )
            if behavior == "url_error_secret":
                raise urllib.error.URLError(
                    f"boom {req.full_url} {CREDS.api_key} {CREDS.api_secret}"
                )
            if behavior == "timeout":
                raise TimeoutError(f"timed out {CREDS.api_secret}")
            if behavior == "ssl_error":
                raise ssl.SSLError(f"cert failed {CREDS.api_key}")
            hdrs = Message()
            hdrs["Content-Type"] = "application/json"
            payload = (
                b'{"serverTime":1765000000000}'
                if urlsplit(req.full_url).path == TIME
                else b"[]"
            )
            return _mock_resp(payload, hdrs, req.full_url, code=200)

    def _make_director():
        d = urllib.request.OpenerDirector()
        d.add_handler(_MockHttpsHandler())
        d.add_handler(urllib.request.HTTPErrorProcessor())
        d.add_handler(urllib.request.HTTPDefaultErrorHandler())
        return d

    # 1. Direct opener HMAC-SHA256 signing & unsigned /fapi/v1/time on both hosts
    for allowed_host in (HOST, TESTNET_HOST):
        seen.clear()
        op = HttpsLiveOpener(
            mode=LIVE,
            live_opt_in=True,
            host=allowed_host,
            timeout_ms=2500,
            trade_credentials=CREDS,
            url_opener=_make_director(),
        )
        mode_state["behavior"] = "ok"
        r_time = op(LiveRequest("GET", TIME, "", {}, host=allowed_host, timeout_ms=4000))
        assert r_time.status == 200
        assert seen[-1][0] == "GET"
        assert seen[-1][1] == f"https://{allowed_host}:443{TIME}"
        assert "x-mbx-apikey" not in seen[-1][2]
        assert seen[-1][3] == pytest.approx(2.5)

        raw_q = "recvWindow=5000&timestamp=1765000000000"
        r_open = op(LiveRequest("GET", OPEN_ORDERS, raw_q, {}, host=allowed_host))
        assert r_open.status == 200
        exp_sig = hmac.new(
            CREDS.api_secret.encode("ascii"), raw_q.encode("ascii"), hashlib.sha256
        ).hexdigest()
        assert sign_usdm_query(raw_q, CREDS.api_secret) == exp_sig
        assert seen[-1][1] == f"https://{allowed_host}:443{OPEN_ORDERS}?{raw_q}&signature={exp_sig}"
        assert seen[-1][2]["x-mbx-apikey"] == CREDS.api_key

    # 2. HTTP 400, 429, 302 redirect refusal, and redacted IO/TLS/timeout errors
    op = HttpsLiveOpener(
        mode=LIVE,
        live_opt_in=True,
        host=HOST,
        trade_credentials=CREDS,
        url_opener=_make_director(),
    )
    mode_state["behavior"] = "http_400"
    r400 = op(LiveRequest("GET", ORDER, "origClientOrderId=c1&symbol=SOLUSDT&timestamp=1", {}))
    assert r400.status == 400 and json.loads(r400.body) == {"code": -2013}

    mode_state["behavior"] = "http_429"
    r429 = op(LiveRequest("GET", OPEN_ORDERS, "timestamp=1", {}))
    assert r429.status == 429 and r429.headers.get("Retry-After") == "5"

    mode_state["behavior"] = "redirect"
    with pytest.raises(SourceBlocked, match="REDIRECTS_FORBIDDEN") as redir_err:
        op(LiveRequest("GET", TIME, "", {}))
    assert redir_err.value.__context__ is None

    for fault in ("url_error_secret", "timeout", "ssl_error"):
        mode_state["behavior"] = fault
        with pytest.raises(SourceBlocked, match="VENUE_IO_UNKNOWN") as io_err:
            op(LiveRequest("GET", OPEN_ORDERS, "timestamp=1", {}))
        assert io_err.value.__context__ is None
        leaked = repr(io_err.value) + str(io_err.value) + caplog.text
        assert CREDS.api_key not in leaked
        assert CREDS.api_secret not in leaked
        assert "signature=" not in leaked

    # 3. Forbidden route / host mismatch rejected before hitting opener
    seen.clear()
    with pytest.raises(SourceBlocked, match="TRADE_ROUTE_FORBIDDEN"):
        op(LiveRequest("POST", "/fapi/v1/leverage", "leverage=10", {}))
    with pytest.raises(SourceBlocked, match="TRADE_ORIGIN_FORBIDDEN"):
        op(LiveRequest("GET", TIME, "", {}, host=TESTNET_HOST))
    assert not seen

    # 4. Full BinanceUsdmLiveAdapter integration over HttpsLiveOpener on testnet host
    v_mem = Venue()
    v_mem.host = TESTNET_HOST

    class _VenueBridgeHandler(urllib.request.BaseHandler):
        def https_open(self, req: urllib.request.Request):
            parts = urlsplit(req.full_url)
            hdrs_in = {k: v for k, v in req.header_items() if k.lower() == "x-mbx-apikey"}
            live_req = LiveRequest(
                req.get_method(),
                parts.path,
                parts.query,
                {"X-MBX-APIKEY": hdrs_in["X-mbx-apikey"]} if "X-mbx-apikey" in hdrs_in else {},
                host=parts.hostname or "",
                port=parts.port or 0,
            )
            # Reuse Venue's wire verification logic on testnet host
            v_mem.requests.append(live_req)
            if live_req.path == TIME:
                rep = response({"serverTime": v_mem.ms})
            elif live_req.path in (OPEN_ORDERS, OPEN_ALGO_ORDERS):
                rep = response([])
            else:
                pytest.fail(f"unexpected path {live_req.path}")
            hdrs = Message()
            for k, val in rep.headers.items():
                hdrs[k] = val
            return _mock_resp(rep.body, hdrs, req.full_url, code=rep.status)

    bridge_director = urllib.request.OpenerDirector()
    bridge_director.add_handler(_VenueBridgeHandler())
    bridge_director.add_handler(urllib.request.HTTPErrorProcessor())
    bridge_director.add_handler(urllib.request.HTTPDefaultErrorHandler())
    testnet_opener = HttpsLiveOpener(
        mode=LIVE,
        live_opt_in=True,
        host=TESTNET_HOST,
        url_opener=bridge_director,
    )
    testnet_adapter = TradeTransportAdapter(
        mode=LIVE,
        live_opt_in=True,
        trade_credentials=CREDS,
        risk_caps=CAPS,
        opener=testnet_opener,
        clock=v_mem,
    )
    assert testnet_adapter.live.open_orders() == ()
    assert len(v_mem.requests) >= 3
    assert all(r.host == TESTNET_HOST for r in v_mem.requests)


def test_https_live_opener_real_loopback_tls_roundtrip(tmp_path):
    """Exercise real urllib HTTPS + TLS 1.2+ handshake strictly over 127.0.0.1 loopback."""
    cert_path = tmp_path / "loopback_fapi.pem"
    key_path = tmp_path / "loopback_fapi.key"
    proc = subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "1",
            "-subj",
            "/CN=fapi.binance.com",
            "-addext",
            "subjectAltName=DNS:fapi.binance.com",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    received: list[tuple[str, str, str | None]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def _handle(self):
            received.append((self.command, self.path, self.headers.get("X-MBX-APIKEY")))
            parts = urlsplit(self.path)
            if parts.path == TIME:
                body = json.dumps({"serverTime": NOW}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif parts.path == OPEN_ORDERS:
                body = b"[]"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif parts.path == ORDER:
                body = b'{"code":-2013,"msg":"Order does not exist."}'
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif parts.path == INCOME:
                self.send_response(302)
                self.send_header("Location", "https://evil.example/redirected")
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()

        do_GET = _handle
        do_POST = _handle
        do_PUT = _handle
        do_DELETE = _handle

        def log_message(self, format, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    loopback_port = server.server_address[1]
    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    srv_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    server.socket = srv_ctx.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        cli_ctx = ssl.create_default_context(cafile=str(cert_path))
        cli_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        cli_ctx.verify_mode = ssl.CERT_REQUIRED
        cli_ctx.check_hostname = True

        class _LoopbackPinConn(http.client.HTTPSConnection):
            def connect(self):
                raw = socket.create_connection(("127.0.0.1", loopback_port), self.timeout)
                self.sock = self._context.wrap_socket(raw, server_hostname=HOST)

        class _LoopbackHttpsHandler(urllib.request.HTTPSHandler):
            def https_open(self, req):
                return self.do_open(_LoopbackPinConn, req, context=self._context)

        director = urllib.request.OpenerDirector()
        director.add_handler(urllib.request.ProxyHandler({}))
        director.add_handler(_LoopbackHttpsHandler(context=cli_ctx))
        director.add_handler(urllib.request.HTTPErrorProcessor())
        director.add_handler(urllib.request.HTTPDefaultErrorHandler())

        op = HttpsLiveOpener(
            mode=LIVE,
            live_opt_in=True,
            host=HOST,
            timeout_ms=5000,
            trade_credentials=CREDS,
            ssl_context=cli_ctx,
            url_opener=director,
        )

        # 1. Unsigned /fapi/v1/time -> 200 over real loopback TLS
        r_time = op(LiveRequest("GET", TIME, "", {}))
        assert r_time.status == 200 and json.loads(r_time.body) == {"serverTime": NOW}

        # 2. Signed /fapi/v1/openOrders -> 200 with verified HMAC-SHA256 on wire
        raw_q = f"recvWindow=5000&timestamp={NOW}"
        r_open = op(LiveRequest("GET", OPEN_ORDERS, raw_q, {}))
        assert r_open.status == 200 and r_open.body == b"[]"
        _, wire_path, wire_key = received[-1]
        assert wire_key == CREDS.api_key
        assert wire_path == f"{OPEN_ORDERS}?{raw_q}&signature={sign_usdm_query(raw_q, CREDS.api_secret)}"

        # 3. Signed /fapi/v1/order -> 400 JSON Reply preserved cleanly
        r_err = op(LiveRequest("GET", ORDER, f"origClientOrderId=c1&symbol=SOLUSDT&timestamp={NOW}", {}))
        assert r_err.status == 400 and json.loads(r_err.body)["code"] == -2013

        # 4. 302 redirect hard-blocked without following
        with pytest.raises(SourceBlocked, match="REDIRECTS_FORBIDDEN"):
            op(LiveRequest("GET", INCOME, f"limit=10&timestamp={NOW}", {}))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_harden_r1_n_infra_03_multiweek_user_trades_pagination_exact_cost():
    """Positions older than 7d paginate backward in bounded 7d chunks to avoid 8dp entryPrice fallback."""
    from urllib.parse import parse_qs

    day_ms = 86_400_000
    ten_days_ago = NOW - 10 * day_ms
    two_days_ago = NOW - 2 * day_ms

    # 3 fills totaling 0.3 SOL at 100.00, 100.01, 100.01 -> avg = 100.0066666666... (non-terminating 8dp)
    # 2 fills occurred 10 days ago (outside default 7d window), 1 fill occurred 2 days ago.
    old_fills = [
        {
            "id": 1001,
            "symbol": "SOLUSDT",
            "orderId": 10,
            "side": "BUY",
            "qty": "0.1",
            "price": "100.00",
            "realizedPnl": "0",
            "commission": "0",
            "commissionAsset": "USDT",
            "time": ten_days_ago,
        },
        {
            "id": 1002,
            "symbol": "SOLUSDT",
            "orderId": 11,
            "side": "BUY",
            "qty": "0.1",
            "price": "100.01",
            "realizedPnl": "0",
            "commission": "0",
            "commissionAsset": "USDT",
            "time": ten_days_ago + 1000,
        },
    ]
    recent_fills = [
        {
            "id": 1003,
            "symbol": "SOLUSDT",
            "orderId": 12,
            "side": "BUY",
            "qty": "0.1",
            "price": "100.01",
            "realizedPnl": "0",
            "commission": "0",
            "commissionAsset": "USDT",
            "time": two_days_ago,
        }
    ]
    exact_cost = D("0.1") * D("100.00") + D("0.1") * D("100.01") + D("0.1") * D("100.01")
    wallet = CAPS.principal_usdt
    rounded_8dp_entry = "100.00666667"  # 0.3 * 100.00666667 = 30.002000001 != 30.002

    trade_queries: list[dict[str, str]] = []
    from quant_transport.clock import Sample

    class _FixedClock:
        def __init__(self, now_ms: int) -> None:
            self._t = now_ms

        def sample(self) -> Sample:
            self._t += 5
            return Sample(self._t, self._t)

    clock = _FixedClock(NOW)

    def _windowed_opener(req: LiveRequest):
        q = {k: vals[0] for k, vals in parse_qs(req.query).items()}
        if req.path == TIME:
            return response({"serverTime": clock._t})
        if req.path == ACCOUNT:
            return response(
                {
                    "snapshotTime": clock._t,
                    "totalWalletBalance": str(wallet),
                    "positions": [
                        {
                            "symbol": "SOLUSDT",
                            "isolated": True,
                            "positionSide": "BOTH",
                            "leverage": "2",
                            "positionAmt": "0.3",
                        }
                    ],
                }
            )
        if req.path == BALANCE:
            return response([{"asset": "USDT", "balance": str(wallet)}])
        if req.path == POSITION_RISK:
            return response(
                [
                    {
                        "symbol": "SOLUSDT",
                        "marginType": "isolated",
                        "positionSide": "BOTH",
                        "leverage": "2",
                        "positionAmt": "0.3",
                        "markPrice": "105",
                        "entryPrice": rounded_8dp_entry,
                    }
                ]
            )
        if req.path in (OPEN_ORDERS, OPEN_ALGO_ORDERS, INCOME):
            return response([])
        if req.path == USER_TRADES:
            trade_queries.append(q)
            if "startTime" not in q:
                return response(recent_fills)
            s_ms = int(q["startTime"])
            e_ms = int(q["endTime"])
            matched = [r for r in (*old_fills, *recent_fills) if s_ms <= r["time"] <= e_ms]
            return response(matched)
        raise AssertionError(f"Unexpected path {req.path}")

    _windowed_opener.host = HOST
    _windowed_opener.port = PORT
    _windowed_opener.verify_tls = True
    _windowed_opener.follow_redirects = False

    adapter = BinanceUsdmLiveAdapter(
        mode=LIVE,
        live_opt_in=True,
        trade_credentials=CREDS,
        risk_caps=CAPS,
        opener=_windowed_opener,
        clock=clock,
    )

    # Without position_open_ms_by_symbol, default 7d window misses old_fills and falls back to 8dp entryPrice
    snap_fallback = adapter.capture()
    assert snap_fallback.cash == wallet - D("0.3") * D(rounded_8dp_entry)
    assert snap_fallback.cash != wallet - exact_cost

    # With position_open_ms_by_symbol pointing 10d back, adapter paginates backward and recovers exact cost
    snap_exact = adapter.capture(position_open_ms_by_symbol={"SOLUSDT": ten_days_ago})
    assert snap_exact.cash == wallet - exact_cost
    assert {r["id"] for r in snap_exact.trades} == {1001, 1002, 1003}
    assert any("startTime" in q and "endTime" in q for q in trade_queries)

