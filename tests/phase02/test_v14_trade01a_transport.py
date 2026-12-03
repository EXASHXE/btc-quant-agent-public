"""TRADE-01A tests against an isolated fixture and the closed live-mode gate."""

import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields, replace
from decimal import Decimal, localcontext

import pytest

from quant_transport.layer2 import ALL_READ_ONLY_ROUTES, SyntheticCredentials
from quant_transport.routes import SourceBlocked
from quant_transport.trade_fixture import FixtureExchange
from quant_transport.trade_routes import ALGO_ORDER, ORDER, TRADE_ROUTES, require_trade_route
from quant_transport.trade_transport import (
    TradeCredentials,
    TradeMode,
    TradeOrderAckV1,
    TradeOrderRequestV1,
    TradeOrderState,
    TradeTransportAdapter,
)


def request(client_id="entry", **changes):
    return replace(TradeOrderRequestV1(client_id, "BTCUSDT", "BUY", "BOTH", "MARKET", 2), **changes)


def simulation(**options):
    fixture = FixtureExchange(**options)
    return TradeTransportAdapter(TradeMode.SIMULATION, fixture=fixture), fixture


def test_locked_fields_and_modes():
    assert [mode.value for mode in TradeMode] == ["DISABLED", "SIMULATION", "LIVE_OWNER_CONFIRMED"]
    assert tuple(field.name for field in fields(TradeOrderRequestV1)) == (
        "client_order_id", "symbol", "side", "position_side", "order_type", "quantity",
        "price", "stop_price", "reduce_only", "time_in_force", "is_algo",
    )
    assert tuple(field.name for field in fields(TradeOrderAckV1)) == (
        "status", "exchange_order_id", "client_order_id", "executed_qty", "avg_price",
        "error_code", "ambiguous",
    )


def test_layer3_route_table_has_only_the_seven_usdm_order_routes():
    expected = {
        ("POST", "/fapi/v1/order"), ("GET", "/fapi/v1/order"), ("PUT", "/fapi/v1/order"),
        ("DELETE", "/fapi/v1/order"), ("POST", "/fapi/v1/algoOrder"),
        ("GET", "/fapi/v1/algoOrder"), ("DELETE", "/fapi/v1/algoOrder"),
    }
    assert isinstance(TRADE_ROUTES, frozenset)
    assert TRADE_ROUTES == expected
    for method, path in expected:
        assert require_trade_route(method, path) == path
    assert {path for _, path in expected}.isdisjoint(ALL_READ_ONLY_ROUTES)

    layer2 = SyntheticCredentials("fixture_readonly_key", "fixture_readonly_secret")
    for path in (ORDER, ALGO_ORDER):
        with pytest.raises(SourceBlocked, match="LAYER2_ROUTE_FORBIDDEN"):
            layer2.sign(path, method="GET", timestamp=1)
        with pytest.raises(SourceBlocked, match="TRADE_SCOPE_FORBIDDEN"):
            require_trade_route("GET", path, scope="PRIVATE_USER_DATA")


@pytest.mark.parametrize(("method", "path"), [
    ("POST", "/api/v3/order"),
    ("DELETE", "/dapi/v1/order"),
    ("GET", "/papi/v1/um/order"),
    ("POST", "/sapi/v1/asset/transfer"),
    ("POST", "/sapi/v1/capital/withdraw/apply"),
    ("POST", "/fapi/v1/leverage"),
    ("GET", "/fapi/v2/account"),
    ("PUT", ALGO_ORDER),
    ("PATCH", ORDER),
    ("get", ORDER),
    ("GET", ORDER + "?symbol=BTCUSDT"),
    ("GET", "https://fapi.binance.com" + ORDER),
])
def test_forbidden_method_or_path(method, path):
    with pytest.raises(SourceBlocked, match="TRADE_ROUTE_FORBIDDEN"):
        require_trade_route(method, path)


@pytest.mark.parametrize("origin", [{"host": "api.binance.com"}, {"port": 80}, {"port": 443.0}])
def test_trade_origin_is_exact(origin):
    with pytest.raises(SourceBlocked, match="TRADE_ORIGIN_FORBIDDEN"):
        require_trade_route("POST", ORDER, **origin)


def test_disabled_never_reads_credentials_or_dispatches(monkeypatch):
    original_lookup = type(os.environ).__getitem__

    def guard_lookup(environment, key):
        assert not key.startswith(("TRADE_", "BINANCE_")), f"unexpected lookup of {key}"
        return original_lookup(environment, key)

    def unexpected_dispatch(*args, **kwargs):
        pytest.fail("disabled transport dispatched to the fixture")

    monkeypatch.setattr(type(os.environ), "__getitem__", guard_lookup)
    for method in ("submit", "amend", "query", "cancel"):
        monkeypatch.setattr(FixtureExchange, method, unexpected_dispatch)
    transport = TradeTransportAdapter(fixture=FixtureExchange())
    assert transport.mode is TradeMode.DISABLED
    calls = (
        (transport.submit, (object(),)), (transport.amend, (object(),)),
        (transport.query, ("BTCUSDT", "entry")), (transport.cancel, ("BTCUSDT", "entry")),
    )
    for call, args in calls:
        with pytest.raises(SourceBlocked, match="TRADE_DISABLED"):
            call(*args)


def test_simulation_uses_only_labeled_fixtures():
    with pytest.raises(SourceBlocked, match="TRADE_FIXTURE_REQUIRED"):
        TradeTransportAdapter(TradeMode.SIMULATION, fixture=object())
    with pytest.raises(SourceBlocked, match="TRADE_MODE_INVALID"):
        TradeTransportAdapter("simulation")

    transport, fixture = simulation()
    another = TradeTransportAdapter(TradeMode.SIMULATION)
    assert transport.mode is fixture.mode is another.mode is TradeMode.SIMULATION
    ack = transport.submit(request())
    assert ack.status is TradeOrderState.ACKNOWLEDGED
    assert ack.exchange_order_id == "SIM-1"
    assert another.query("BTCUSDT", "entry").error_code == "ORDER_NOT_FOUND"


def test_live_mode_requires_explicit_opt_in_and_dedicated_trade_credentials():
    mode = TradeMode.LIVE_OWNER_CONFIRMED
    layer2 = SyntheticCredentials("fixture_readonly_key", "fixture_readonly_secret")
    trade_credentials = TradeCredentials("fixture_trade_key", "fixture_trade_secret")
    with pytest.raises(SourceBlocked, match="TRADE_LIVE_OPT_IN_REQUIRED"):
        TradeTransportAdapter(mode, live_opt_in=1, trade_credentials=trade_credentials)
    for credentials in (None, layer2, TradeCredentials("NOT_CONFIGURED", "NOT_CONFIGURED"),
                        TradeCredentials("fixture_trade_key", " ")):
        with pytest.raises(SourceBlocked, match="TRADE_LIVE_CREDENTIALS_REQUIRED"):
            TradeTransportAdapter(mode, live_opt_in=True, trade_credentials=credentials)
    with pytest.raises(SourceBlocked, match="TRADE_LIVE_UNAVAILABLE"):
        TradeTransportAdapter(mode, live_opt_in=True, trade_credentials=trade_credentials)
    assert "fixture_trade" not in repr(trade_credentials)


@pytest.mark.parametrize(("position_side", "entry_side", "exit_side", "sign"), [
    ("BOTH", "BUY", "SELL", 1),
    ("BOTH", "SELL", "BUY", -1),
    ("LONG", "BUY", "SELL", 1),
    ("SHORT", "SELL", "BUY", -1),
])
def test_open_add_reduce_and_close_with_partial_fills(position_side, entry_side, exit_side, sign):
    transport, fixture = simulation()
    entry = request(position_side=position_side, side=entry_side)
    assert transport.submit(entry).executed_qty == 0
    assert fixture.position(entry.symbol, position_side) == 0

    with localcontext(prec=2):
        partial = fixture.fill(entry.symbol, "entry", "0.75", 101)
        full = fixture.fill(entry.symbol, "entry", "1.25", 103)
    assert partial.status is TradeOrderState.PARTIALLY_FILLED
    assert partial.executed_qty == Decimal("0.75")
    assert partial.avg_price == 101
    assert full.status is TradeOrderState.FILLED
    assert full.executed_qty == 2
    assert full.avg_price == Decimal("102.25")

    add = replace(entry, client_order_id="add", quantity=1)
    transport.submit(add)
    fixture.fill(entry.symbol, "add", 1, 99)
    assert fixture.position(entry.symbol, position_side) == 3 * sign

    reduce = replace(add, client_order_id="reduce", side=exit_side, reduce_only=True)
    transport.submit(reduce)
    fixture.fill(entry.symbol, "reduce", 1, 99)
    assert fixture.position(entry.symbol, position_side) == 2 * sign

    close = replace(reduce, client_order_id="close", quantity=2)
    transport.submit(close)
    assert fixture.fill(entry.symbol, "close", 2, 99).status is TradeOrderState.FILLED
    assert fixture.position(entry.symbol, position_side) == 0
    assert transport.submit(replace(close, client_order_id="no-position")).error_code == "REDUCE_ONLY_VIOLATION"


def test_ordinary_limit_amend_and_cancel_preserve_partial_fill_and_id():
    transport, fixture = simulation()
    original = request(order_type="LIMIT", price=100, time_in_force="GTC")
    ack = transport.submit(original)
    assert fixture.fill("BTCUSDT", "entry", 1, 101).error_code == "FILL_PRICE_OUTSIDE_LIMIT"
    partial = fixture.fill("BTCUSDT", "entry", 1, 99)
    assert partial.status is TradeOrderState.PARTIALLY_FILLED
    assert transport.amend(replace(original, quantity=1)).error_code == "AMEND_QUANTITY_TOO_SMALL"
    assert transport.amend(replace(original, side="SELL")).error_code == "AMEND_FIELDS_FORBIDDEN"
    amended = replace(original, price=95, quantity=3)
    assert transport.amend(amended) == partial
    assert transport.submit(original) == partial
    assert transport.submit(amended).error_code == "CLIENT_ORDER_ID_CONFLICT"
    assert fixture.fill("BTCUSDT", "entry", 1, 96).error_code == "FILL_PRICE_OUTSIDE_LIMIT"

    second = fixture.fill("BTCUSDT", "entry", 1, 95)
    assert second.status is TradeOrderState.PARTIALLY_FILLED
    assert second.executed_qty == 2
    canceled = transport.cancel("BTCUSDT", "entry")
    assert canceled.status is TradeOrderState.CANCELED
    assert canceled.executed_qty == 2
    assert canceled.avg_price == 97
    assert canceled.exchange_order_id == ack.exchange_order_id
    assert transport.cancel("BTCUSDT", "entry") == canceled
    assert transport.query("BTCUSDT", "entry") == canceled
    assert fixture.fill("BTCUSDT", "entry", 1, 95).error_code == "ORDER_NOT_FILLABLE"
    assert transport.amend(amended).error_code == "ORDER_NOT_AMENDABLE"
    assert fixture.position("BTCUSDT") == 2


@pytest.mark.parametrize(("side", "kind", "stop", "inactive_mark", "price"), [
    ("SELL", "STOP_MARKET", 90, 91, 89),
    ("SELL", "TAKE_PROFIT", 110, 109, 110),
    ("BUY", "STOP", 110, 109, 110),
    ("BUY", "TAKE_PROFIT_MARKET", 90, 91, 89),
])
def test_algo_protection_triggers_and_fills_on_its_own_route(side, kind, stop, inactive_mark, price):
    transport, fixture = simulation()
    entry = request(side="BUY" if side == "SELL" else "SELL")
    transport.submit(entry)
    fixture.fill("BTCUSDT", "entry", 2, 100)
    protection = request(
        "protection", side=side, order_type=kind, stop_price=stop, reduce_only=True, is_algo=True,
        price=price if kind in {"STOP", "TAKE_PROFIT"} else None,
    )
    submitted = transport.submit(protection)
    assert submitted.status is TradeOrderState.ACKNOWLEDGED
    assert transport.query("BTCUSDT", "protection").error_code == "ORDER_NOT_FOUND"
    assert transport.cancel("BTCUSDT", "protection").error_code == "ORDER_NOT_FOUND"
    with pytest.raises(SourceBlocked, match="TRADE_ROUTE_FORBIDDEN"):
        transport.amend(protection)

    fixture.trigger("BTCUSDT", "protection", inactive_mark)
    assert fixture.fill("BTCUSDT", "protection", 1, price, is_algo=True).error_code == "ORDER_NOT_TRIGGERED"
    fixture.trigger("BTCUSDT", "protection", stop)
    fixture.trigger("BTCUSDT", "protection", inactive_mark)
    partial = fixture.fill("BTCUSDT", "protection", 1, price, is_algo=True)
    assert partial.status is TradeOrderState.PARTIALLY_FILLED
    assert transport.query("BTCUSDT", "protection", is_algo=True) == partial
    canceled = transport.cancel("BTCUSDT", "protection", is_algo=True)
    assert canceled.status is TradeOrderState.CANCELED
    assert canceled.executed_qty == 1
    assert abs(fixture.position("BTCUSDT")) == 1


def test_reduce_only_exits_cannot_reverse_across_competing_fills():
    transport, fixture = simulation()
    transport.submit(request())
    fixture.fill("BTCUSDT", "entry", 2, 100)
    wrong_side = request("wrong-side", reduce_only=True)
    oversize = request("oversize", side="SELL", quantity=3, reduce_only=True)
    for invalid in (wrong_side, oversize):
        assert transport.submit(invalid).error_code == "REDUCE_ONLY_VIOLATION"

    first = request(
        "take-profit", side="SELL", order_type="LIMIT", price=105, quantity=1, reduce_only=True,
    )
    second = request("stop", side="SELL", order_type="STOP_MARKET", stop_price=95,
                     reduce_only=True, is_algo=True)
    transport.submit(first)
    transport.submit(second)
    fixture.fill("BTCUSDT", "take-profit", 1, 105)
    fixture.trigger("BTCUSDT", "stop", 94)
    result = fixture.fill("BTCUSDT", "stop", 2, 94, is_algo=True)
    assert result.status is TradeOrderState.CANCELED
    assert result.error_code == "REDUCE_ONLY_REMAINDER_CANCELED"
    assert result.executed_qty == 1
    assert fixture.position("BTCUSDT") == 0


@pytest.mark.parametrize("is_algo", [False, True])
def test_simulated_timeout_reconciles_by_id_without_duplicating_order(is_algo):
    transport, fixture = simulation(timeout_after_accept={"uncertain"})
    cmd = request("uncertain")
    if is_algo:
        transport.submit(request())
        fixture.fill("BTCUSDT", "entry", 2, 100)
        cmd = replace(cmd, side="SELL", stop_price=90, order_type="STOP_MARKET",
                      reduce_only=True, is_algo=True)
    timeout = transport.submit(cmd)
    assert timeout.status is TradeOrderState.UNKNOWN
    assert timeout.ambiguous and timeout.exchange_order_id is None
    assert timeout.error_code == "SIMULATED_TIMEOUT"

    reconciled = transport.query("BTCUSDT", "uncertain", is_algo=is_algo)
    assert reconciled.status is TradeOrderState.ACKNOWLEDGED and not reconciled.ambiguous
    assert transport.query("ETHUSDT", "uncertain", is_algo=is_algo).error_code == "ORDER_NOT_FOUND"
    assert transport.query("BTCUSDT", "uncertain", is_algo=not is_algo).error_code == "ORDER_NOT_FOUND"
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(transport.submit, [cmd] * 8)) == [reconciled] * 8
    assert transport.submit(replace(cmd, quantity=1)).error_code == "CLIENT_ORDER_ID_CONFLICT"

    if is_algo:
        fixture.trigger("BTCUSDT", "uncertain", 90)
    filled = fixture.fill("BTCUSDT", "uncertain", 2, 90, is_algo=is_algo)
    assert filled.status is TradeOrderState.FILLED
    assert transport.query("BTCUSDT", "uncertain", is_algo=is_algo) == filled
    assert transport.submit(cmd) == filled
    assert fixture.position("BTCUSDT") == (0 if is_algo else 2)


@pytest.mark.parametrize("changes", [
    {"quantity": True},
    {"quantity": 0},
    {"quantity": -1},
    {"quantity": "NaN"},
    {"quantity": "Infinity"},
    {"quantity": "1e-99"},
    {"quantity": "1e99"},
    {"client_order_id": " "},
    {"symbol": "BTCUSD_PERP"},
    {"side": "buy"},
    {"position_side": "long"},
    {"position_side": "SHORT"},
    {"order_type": "LIMIT"},
    {"order_type": "STOP_MARKET", "stop_price": 90},
    {"order_type": "STOP_MARKET", "stop_price": 90, "is_algo": True},
    {"time_in_force": "IOC"},
])
def test_invalid_order_is_rejected_without_a_venue_id(changes):
    transport, fixture = simulation()
    ack = transport.submit(request(**changes))
    assert ack.status is TradeOrderState.REJECTED
    assert ack.error_code
    assert ack.exchange_order_id is None
    assert fixture.position("BTCUSDT") == 0
    assert transport.submit(request("valid")).exchange_order_id == "SIM-1"
