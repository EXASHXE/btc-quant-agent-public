"""Explicit, single-writer USD-M live adapter over signed HTTPS transport."""

from __future__ import annotations

import re
from decimal import Decimal, localcontext
from threading import RLock
from urllib.parse import urlencode

from ..clock import TIMING_MODEL, Sample, SystemClock, VenueTime, check_elapsed
from ..http_entity import json_body
from ..layer2 import (
    ACCOUNT,
    BALANCE,
    HISTORY_WINDOW_MS,
    INCOME,
    OPEN_ALGO_ORDERS,
    OPEN_ORDERS,
    POSITION_RISK,
    USER_TRADES,
)
from ..routes import PORT, TIME, SourceBlocked, is_symbol, require
from ..trade_routes import (
    ALGO_ORDER,
    ORDER,
    TradeCredentials,
    TradeMode,
    TradeOrderAckV1,
    TradeOrderRequestV1,
    TradeOrderState,
    order_route,
    require_trade_route,
)
from ..transport_v3 import Reply
from .orders import (
    _ALGO_TRANSIENT_CODES,
    LiveRiskCaps,
    VenueOrder,
    VenueSnapshot,
    _ack,
    _order,
    build_order_identity,
    build_order_params,
    check_order_risk,
)
from .pagination import exact_symbol_cost, fetch_symbol_trades_windowed
from .signing import (
    _ERRORS,
    _INVALID,
    _MAX_BODY_BYTES,
    _MONEY,
    _POLICY,
    _READ,
    _STALE,
    _ZERO,
    ALLOWED_LIVE_HOSTS,
    LiveOpener,
    LiveRequest,
    _rows,
    _validate_credentials,
    number,
    sign_usdm_query,
)


class BinanceUsdmLiveAdapter:
    """One explicitly approved origin and a closed set of wire operations."""

    mode = TradeMode.LIVE_OWNER_CONFIRMED

    def __init__(
        self,
        *,
        mode=TradeMode.DISABLED,
        live_opt_in=False,
        trade_credentials: TradeCredentials | None = None,
        risk_caps: LiveRiskCaps | None = None,
        opener: LiveOpener | None = None,
        clock: SystemClock | None = None,
        recv_window=5000,
    ):
        require(mode is self.mode, "TRADE_DISABLED")
        require(live_opt_in is True, "TRADE_LIVE_OPT_IN_REQUIRED")
        _validate_credentials(trade_credentials)
        require(type(risk_caps) is LiveRiskCaps, "TRADE_LIVE_UNAVAILABLE_RISK_CAPS_REQUIRED")
        require(type(recv_window) is int and 1 <= recv_window <= 5000, "INVALID_RECV_WINDOW")
        self._opener = opener
        self._check_origin()
        self.caps = risk_caps
        self._credentials = trade_credentials
        self._clock = clock if clock is not None else SystemClock()
        self._window = recv_window
        self._venue: VenueTime | None = None
        self._last_timestamp = 0
        self._cooldown = 0
        self._last_capture = 0
        self._sent: dict[str, TradeOrderRequestV1] = {}
        self._unknown: dict[str, int] = {}
        self._lock = RLock()

    def _check_origin(self):
        op = self._opener
        require(
            callable(op)
            and getattr(op, "host", None) in ALLOWED_LIVE_HOSTS
            and type(getattr(op, "port", None)) is int
            and op.port == PORT
            and getattr(op, "verify_tls", None) is True
            and getattr(op, "follow_redirects", None) is False,
            "TRADE_ORIGIN_FORBIDDEN",
        )

    def _send(self, method, path, params=None):
        if path in _READ or path == TIME:
            require(method == "GET", "LAYER2_GET_REQUIRED")
        else:
            require_trade_route(method, path)
        self._check_origin()
        require(self._clock.sample().mono_ms >= self._cooldown, "VENUE_COOLDOWN")
        headers = {}
        query = ""
        if path != TIME:
            stamp = self.now_ms()
            self._last_timestamp = stamp
            query = urlencode(
                sorted({**(params or {}), "timestamp": stamp, "recvWindow": self._window}.items())
            )
            digest = sign_usdm_query(query, self._credentials.api_secret)
            query += "&signature=" + digest
            headers["X-MBX-APIKEY"] = self._credentials.api_key
        # Do not propagate the opener's exception, URL, response text or exception context.
        try:
            reply = self._opener(
                LiveRequest(
                    method,
                    path,
                    query,
                    headers,
                    host=self._opener.host,
                    port=self._opener.port,
                )
            )
        except Exception:  # noqa: BLE001 - never propagate opener details
            reply = None
        require(
            isinstance(reply, Reply) and type(reply.status) is int and type(reply.headers) is dict,
            "VENUE_IO_UNKNOWN",
        )
        if reply.status in (418, 429):
            delay = 120 if reply.status == 418 else 60
            for key, value in reply.headers.items():
                if (
                    type(key) is str
                    and key.lower() == "retry-after"
                    and re.fullmatch("[0-9]{1,10}", str(value))
                ):
                    delay = max(1, int(value))
            self._cooldown = self._clock.sample().mono_ms + delay * 1000
            raise SourceBlocked("IP_BANNED" if reply.status == 418 else "RATE_LIMITED")
        require(reply.status < 500 and reply.status != 408, "VENUE_IO_UNKNOWN")
        require(type(reply.body) is bytes and len(reply.body) <= _MAX_BODY_BYTES, _INVALID)
        try:
            body = json_body(reply.body)
        except ValueError:
            body = None
        require(type(body) in (dict, list), _INVALID)
        code = body.get("code") if type(body) is dict else None
        if type(code) is int and code < 0 and (reply.status == 200 or 400 <= reply.status < 500):
            if code == -1021 and path != TIME:
                self._venue = None
                self.sync()
            raise SourceBlocked(_ERRORS.get(code, "VENUE_IO_UNKNOWN"))
        require(reply.status == 200, "VENUE_IO_UNKNOWN")
        return body

    def sync(self) -> VenueTime:
        start: Sample = self._clock.sample()
        body = self._send("GET", TIME)
        require(type(body) is dict, _INVALID)
        end = self._clock.sample()
        bracket = VenueTime.bracket(start, end, body.get("serverTime"))
        if self._venue is not None:
            check_elapsed(self._venue.anchor, end, TIMING_MODEL)
            prior = self._venue.projected(end)
            require(
                bracket.lower_ms >= self._venue.lower_ms
                and bracket.upper_ms >= prior.lower_ms - TIMING_MODEL.edge_skew_ms,
                _STALE,
            )
            self._venue.reconcile(bracket)
        self._venue = bracket
        return bracket

    def now_ms(self) -> int:
        venue = self._venue or self.sync()
        now = self._clock.sample()
        check_elapsed(venue.anchor, now, TIMING_MODEL)
        if now.mono_ms - venue.anchor.mono_ms > TIMING_MODEL.fast_freshness_ms:
            venue = self.sync()
            now = venue.anchor
        projected = venue.projected(now)
        projected.check_width(TIMING_MODEL)
        return (projected.lower_ms + projected.upper_ms) // 2

    def local_ms(self) -> int:
        """Local receipt/ledger time must remain available during a venue outage or cooldown."""
        sample = self._clock.sample()
        if self._venue is None:
            return sample.wall_ms
        projected = self._venue.projected(sample)
        return (projected.lower_ms + projected.upper_ms) // 2

    def _symbol(self, symbol):
        require(is_symbol(symbol) and symbol in self.caps.symbols, "SYMBOL_NOT_ALLOWED")
        return symbol

    def _account(self):
        account = self._send("GET", ACCOUNT)
        require(type(account) is dict, _INVALID)
        wallet = number(account.get("totalWalletBalance"))
        require(0 < wallet <= self.caps.principal_usdt, "PRINCIPAL_CAP_EXCEEDED")
        risks = _rows(self._send("GET", POSITION_RISK))
        positions, marks, leverage_by_symbol = {}, {}, {}
        cash = wallet
        for row in risks:
            symbol = row.get("symbol")
            pos = number(row.get("positionAmt"))
            if not pos and symbol not in self.caps.symbols:
                continue
            self._symbol(symbol)
            leverage = number(row.get("leverage"))
            require(
                symbol not in marks
                and row.get("marginType") == "isolated"
                and row.get("positionSide") == "BOTH"
                and leverage == int(leverage)
                and 1 <= leverage <= self.caps.max_leverage,
                _POLICY,
            )
            leverage_by_symbol[symbol] = leverage
            marks[symbol] = number(row.get("markPrice"), positive=True)
            if pos:
                positions[symbol] = pos
                # The kernel carries signed inventory at cost, USD-M reports wallet balance.
                cash -= pos * number(row.get("entryPrice"), positive=True)
        require(marks.keys() == self.caps.symbols, _POLICY)
        for row in _rows(account.get("positions", [])):
            symbol = row.get("symbol")
            require(symbol in marks or number(row.get("positionAmt")) == 0, _POLICY)
            if symbol in marks:
                require(
                    row.get("isolated") is True
                    and row.get("positionSide") == "BOTH"
                    and number(row.get("leverage")) == leverage_by_symbol[symbol]
                    and number(row.get("positionAmt")) == positions.get(symbol, _ZERO),
                    _POLICY,
                )
        return account, wallet, cash, positions, marks

    def open_orders(self):
        started = self.now_ms()
        result = []
        for route in (OPEN_ORDERS, OPEN_ALGO_ORDERS):
            for row in _rows(self._send("GET", route)):
                item = _order(row, route == OPEN_ALGO_ORDERS)
                self._symbol(item.symbol)
                require(item.updated_ms <= self.now_ms() + TIMING_MODEL.edge_skew_ms, _STALE)
                require(
                    item.ack.status
                    in (TradeOrderState.ACKNOWLEDGED, TradeOrderState.PARTIALLY_FILLED)
                    or (item.is_algo and item.ack.error_code in _ALGO_TRANSIENT_CODES),
                    _INVALID,
                )
                result.append(item)
        require(len({o.ack.client_order_id for o in result}) == len(result), _INVALID)
        require(self.now_ms() - started <= TIMING_MODEL.fast_freshness_ms, _STALE)
        return tuple(result)

    @staticmethod
    def _exact_symbol_cost(rows: list[dict], expected_pos: Decimal) -> Decimal | None:
        return exact_symbol_cost(rows, expected_pos)

    def _fetch_symbol_trades_windowed(
        self,
        symbol: str,
        *,
        end_ms: int,
        open_ms: int,
        seed_rows: list[dict],
    ) -> list[dict]:
        return fetch_symbol_trades_windowed(
            self._send, symbol, end_ms=end_ms, open_ms=open_ms, seed_rows=seed_rows
        )

    def capture(
        self,
        *,
        previous_ms=0,
        position_open_ms_by_symbol: dict[str, int] | None = None,
    ) -> VenueSnapshot:
        with self._lock, localcontext(_MONEY):
            start = self.sync()
            account, wallet, fallback_cash, positions, marks = self._account()
            balances = _rows(self._send("GET", BALANCE))
            require(
                [number(row.get("balance")) for row in balances if row.get("asset") == "USDT"]
                == [wallet],
                "BALANCE_MISMATCH",
            )
            orders = self.open_orders()
            trades = []
            trades_by_symbol: dict[str, list[dict]] = {}
            for symbol in sorted(self.caps.symbols):
                rows = _rows(self._send("GET", USER_TRADES, {"symbol": symbol, "limit": 1000}))
                require(
                    len(rows) < 1000 and all(r.get("symbol") == symbol for r in rows),
                    "INCOMPLETE_TRADE_HISTORY",
                )
                trades_by_symbol[symbol] = rows
                trades.extend(rows)
            # Derive exact inventory cost basis from USER_TRADES so 8dp positionRisk.entryPrice
            # rounding on non-terminating average fills does not create spurious cash_diff.
            exact_costs: list[Decimal] = []
            exact_ok = True
            expanded = False
            for symbol, pos in positions.items():
                cost = self._exact_symbol_cost(trades_by_symbol.get(symbol, []), pos)
                if (
                    cost is None
                    and position_open_ms_by_symbol is not None
                    and symbol in position_open_ms_by_symbol
                ):
                    open_ms = position_open_ms_by_symbol[symbol]
                    if type(open_ms) is int and 0 <= open_ms < start.lower_ms - HISTORY_WINDOW_MS:
                        merged = self._fetch_symbol_trades_windowed(
                            symbol,
                            end_ms=start.upper_ms,
                            open_ms=open_ms,
                            seed_rows=trades_by_symbol.get(symbol, []),
                        )
                        trades_by_symbol[symbol] = merged
                        expanded = True
                        cost = self._exact_symbol_cost(merged, pos)
                if cost is None:
                    exact_ok = False
                    break
                exact_costs.append(cost)
            if expanded:
                trades = [
                    r for sym in sorted(self.caps.symbols) for r in trades_by_symbol.get(sym, [])
                ]
            cash = wallet - sum(exact_costs, _ZERO) if exact_ok else fallback_cash
            income = _rows(self._send("GET", INCOME, {"limit": 1000}))
            require(len(income) < 1000, "INCOMPLETE_INCOME_HISTORY")
            end = self.sync()
            # updateTime on a position/order is a mutation time, not a snapshot timestamp.
            stamp = account.get("snapshotTime", start.lower_ms + 1)
            require(
                type(stamp) is int
                and stamp >= max(previous_ms, self._last_capture)
                and stamp >= start.lower_ms - TIMING_MODEL.edge_skew_ms
                and stamp <= end.upper_ms
                and end.upper_ms - min(stamp, start.lower_ms) <= TIMING_MODEL.fast_freshness_ms,
                _STALE,
            )
            self._last_capture = stamp
            return VenueSnapshot(
                stamp, cash, positions, marks, orders, tuple(trades), tuple(income)
            )

    def _params(self, request):
        return build_order_params(request, self._symbol)

    def _risk(self, request, *, amend=False):
        account, wallet, _, positions, marks = self._account()
        check_order_risk(
            request=request,
            caps=self.caps,
            account=account,
            wallet=wallet,
            positions=positions,
            marks=marks,
            last_capture=self._last_capture,
            unknown=self._unknown,
            now_ms_fn=self.now_ms,
            open_orders_fn=self.open_orders,
            amend=amend,
        )

    def _dispatch(self, method, path, params, symbol, cid):
        try:
            row = self._send(method, path, params)
            return _ack(row, path == ALGO_ORDER, symbol=symbol, client=cid)
        except SourceBlocked as exc:
            if method == "POST" and exc.code in {
                "GTX_POST_ONLY_REJECTED",
                "INSUFFICIENT_MARGIN",
                "WOULD_IMMEDIATELY_TRIGGER",
                "TIMESTAMP_DRIFT",
                "RATE_LIMITED",
                "IP_BANNED",
            }:
                return TradeOrderAckV1(TradeOrderState.REJECTED, None, cid, error_code=exc.code)
            return TradeOrderAckV1(
                TradeOrderState.UNKNOWN, None, cid, error_code=exc.code, ambiguous=True
            )

    def submit(self, request: TradeOrderRequestV1) -> TradeOrderAckV1:
        with self._lock, localcontext(_MONEY):
            params = self._params(request)
            cid = request.client_order_id
            require(cid not in self._sent, "QUERY_BEFORE_RETRY")
            self._risk(request)
            stamp = self.now_ms()
            self._sent[cid] = request
            self._unknown[cid] = stamp
            ack = self._dispatch(
                "POST", order_route("POST", is_algo=request.is_algo), params, request.symbol, cid
            )
            if ack.ambiguous:
                self._unknown[cid] = max(stamp, self._last_timestamp)
            else:
                del self._unknown[cid]
            return ack

    def _identity(self, symbol, client_order_id, is_algo, exchange_order_id):
        return build_order_identity(
            symbol,
            client_order_id,
            is_algo,
            exchange_order_id,
            validate_symbol=self._symbol,
            sent=self._sent,
        )

    def lookup(self, symbol, cid, *, is_algo=False, submitted_ms=None) -> VenueOrder | None:
        """None means two exact negative queries, the latter past the signed acceptance window."""
        with self._lock:
            params = self._identity(symbol, cid, is_algo, None)
            path = order_route("GET", is_algo=is_algo)
            for attempt in range(2):
                try:
                    row = self._send("GET", path, params)
                except SourceBlocked as exc:
                    if exc.code != "NO_SUCH_ORDER":
                        raise
                else:
                    item = _order(row, is_algo, symbol=symbol, client=cid)
                    self._unknown.pop(cid, None)
                    return item
                settled = self.sync()
                sent = self._unknown.get(cid, submitted_ms)
                require(
                    type(sent) is int and settled.lower_ms > sent + self._window,
                    "ORDER_SETTLEMENT_PENDING",
                )
                if attempt:
                    self._unknown.pop(cid, None)
                    return None

    def query(self, symbol, client_order_id=None, *, is_algo=False, exchange_order_id=None):
        self._identity(symbol, client_order_id, is_algo, exchange_order_id)
        try:
            item = self.lookup(symbol, client_order_id, is_algo=is_algo)
        except SourceBlocked as exc:
            return TradeOrderAckV1(
                TradeOrderState.UNKNOWN, None, client_order_id, error_code=exc.code, ambiguous=True
            )
        return (
            item.ack
            if item
            else TradeOrderAckV1(
                TradeOrderState.REJECTED, None, client_order_id, error_code="NO_SUCH_ORDER"
            )
        )

    def amend(self, request):
        with self._lock, localcontext(_MONEY):
            params = self._params(request)
            require(not request.is_algo and request.order_type == "LIMIT", "LIMIT_AMEND_ONLY")
            cid = request.client_order_id
            existing = self.lookup(request.symbol, cid)
            require(
                existing
                and existing.order_type == "LIMIT"
                and existing.side == request.side
                and existing.reduce_only == request.reduce_only
                and existing.tif == request.time_in_force
                and existing.ack.executed_qty < number(request.quantity) <= existing.quantity,
                "INVALID_AMEND",
            )
            self._risk(request, amend=True)
            # USD-M modify keeps the original TIF/reduceOnly. Never send a replacement POST.
            fields = {k: params[k] for k in ("symbol", "side", "quantity", "price")}
            fields["origClientOrderId"] = cid
            return self._dispatch("PUT", ORDER, fields, request.symbol, cid)

    def amend_order(self, symbol, *, client_order_id, exchange_order_id, side, quantity, price):
        self._identity(symbol, client_order_id, False, exchange_order_id)
        request = self._sent.get(client_order_id)
        require(request and request.side == side, "INVALID_AMEND")
        return self.amend(
            TradeOrderRequestV1(
                client_order_id,
                symbol,
                side,
                "BOTH",
                "LIMIT",
                quantity,
                price,
                reduce_only=request.reduce_only,
                time_in_force=request.time_in_force,
            )
        )

    def cancel(self, symbol, client_order_id=None, *, is_algo=False, exchange_order_id=None):
        with self._lock, localcontext(_MONEY):
            cid = client_order_id
            params = self._identity(symbol, cid, is_algo, exchange_order_id)
            require(cid not in self._unknown, "QUERY_BEFORE_RETRY")
            if is_algo or cid not in self._sent:
                old = self.lookup(symbol, cid, is_algo=is_algo)
                require(old is not None, "UNKNOWN_ALGO_ORDER")
                pos = self._account()[3].get(symbol, _ZERO)
                if pos and old.order_type == "STOP_MARKET":
                    require(
                        any(
                            o.ack.client_order_id != cid and o.covers(symbol, pos, old.stop)
                            for o in self.open_orders()
                        ),
                        "UNVERIFIED_REPLACEMENT",
                    )
            return self._dispatch(
                "DELETE", order_route("DELETE", is_algo=is_algo), params, symbol, cid
            )
