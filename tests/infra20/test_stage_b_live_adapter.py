"""Offline Stage B acceptance. The only opener is a stateful in-memory USD-M double."""

import hashlib
import hmac
import json
import re
import ssl
from dataclasses import replace
from decimal import Decimal as D
from urllib.parse import parse_qsl

import pytest
from quant_api.config import Config
from quant_api.execution_store import ExecutionReader
from quant_api.execution_worker import ExecutionWorker, StageBWorkerConfig

from quant_core.execution_kernel import (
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
from quant_transport.binance_usdm_live import BinanceUsdmLiveAdapter, LiveRiskCaps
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
