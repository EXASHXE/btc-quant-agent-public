"""Verified local exchange observations and resumable, bounded history reads."""

import re
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path

from quant_transport.layer2 import ALL_ORDERS, HISTORY_WINDOW_MS, INCOME, USER_TRADES, HistoryPage
from quant_transport.routes import SourceBlocked, require

from .monitoring_contracts import utc_timestamp
from .review_storage import review_db

APP_ID = 0x51484953
EXCHANGE_HISTORY_DB = "exchange_history.sqlite"
MAX_PAGES_PER_SYNC = 16

_SCHEMA = (
    """CREATE TABLE user_trades (
        symbol TEXT NOT NULL, trade_id INTEGER NOT NULL, order_id INTEGER NOT NULL,
        time_ms INTEGER NOT NULL, side TEXT NOT NULL, price TEXT NOT NULL, quantity TEXT NOT NULL,
        realized_pnl TEXT NOT NULL, margin_asset TEXT NOT NULL, commission TEXT NOT NULL,
        commission_asset TEXT NOT NULL, PRIMARY KEY(symbol, trade_id)
    ) WITHOUT ROWID""",
    "CREATE INDEX trades_by_order ON user_trades(symbol, order_id)",
    """CREATE TABLE income (
        symbol TEXT NOT NULL, income_type TEXT NOT NULL, transaction_id INTEGER NOT NULL,
        time_ms INTEGER NOT NULL, asset TEXT NOT NULL, amount TEXT NOT NULL, trade_id INTEGER,
        PRIMARY KEY(symbol, income_type, transaction_id)
    ) WITHOUT ROWID""",
    "CREATE INDEX income_by_trade ON income(symbol, trade_id)",
    """CREATE TABLE historical_orders (
        symbol TEXT NOT NULL, order_id INTEGER NOT NULL, time_ms INTEGER NOT NULL, updated_ms INTEGER NOT NULL,
        side TEXT NOT NULL, status TEXT NOT NULL, order_type TEXT NOT NULL, original_quantity TEXT NOT NULL,
        executed_quantity TEXT NOT NULL, average_price TEXT NOT NULL, PRIMARY KEY(symbol, order_id)
    ) WITHOUT ROWID""",
    """CREATE TABLE history_cursors (
        route TEXT NOT NULL, symbol TEXT NOT NULL, started_ms INTEGER NOT NULL, next_ms INTEGER NOT NULL,
        target_ms INTEGER NOT NULL, probe_end_ms INTEGER, income_page INTEGER NOT NULL, paging_limit INTEGER,
        PRIMARY KEY(route, symbol)
    ) WITHOUT ROWID""",
)
_DECIMAL = re.compile(r"-?[0-9]{1,30}(?:\.[0-9]{1,30})?")
_ASSET = re.compile(r"[A-Z0-9]{1,16}")
_INCOME_TYPE = re.compile(r"[A-Z][A-Z_]{1,39}")
_ORDER_STATUS = frozenset({"NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"})
_ORDER_TYPE = frozenset({"LIMIT", "MARKET", "STOP", "STOP_MARKET", "TAKE_PROFIT", "TAKE_PROFIT_MARKET",
                         "TRAILING_STOP_MARKET", "LIQUIDATION", "LIMIT_MAKER"})


@dataclass(frozen=True, slots=True)
class UserTradeSnapshotV1:
    symbol: str
    trade_id: int
    order_id: int
    time_ms: int
    side: str
    price: str
    quantity: str
    realized_pnl: str
    margin_asset: str
    commission: str
    commission_asset: str


@dataclass(frozen=True, slots=True)
class IncomeSnapshotV1:
    symbol: str
    income_type: str
    transaction_id: int
    time_ms: int
    asset: str
    amount: str
    trade_id: int | None


@dataclass(frozen=True, slots=True)
class HistoricalOrderSnapshotV1:
    symbol: str
    order_id: int
    time_ms: int
    updated_ms: int
    side: str
    status: str
    order_type: str
    original_quantity: str
    executed_quantity: str
    average_price: str


@dataclass(frozen=True, slots=True)
class HistorySyncV1:
    route: str
    symbol: str
    status: str
    pages: int
    next_ms: int
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class _Cursor:
    started_ms: int
    next_ms: int
    target_ms: int
    probe_end_ms: int | None = None
    income_page: int = 1
    paging_limit: int | None = None


def _check(condition):
    require(condition, "EXCHANGE_HISTORY_RESPONSE_INVALID")


def _id(value):
    _check(type(value) is int and 0 <= value < 2**63)
    return value


def _match(value, pattern):
    _check(type(value) is str and pattern.fullmatch(value))
    return value


def _choice(value, choices):
    _check(type(value) is str and value in choices)
    return value


def _amount(value, *, signed=False, positive=False):
    value = _match(value, _DECIMAL)
    amount = Decimal(value)
    _check((signed or amount >= 0) and (not positive or amount > 0))
    if amount == 0:
        return "0"
    return value.rstrip("0").rstrip(".") if "." in value else value


def _trade_id(value):
    if value is None or value == "":
        return None
    if type(value) is str:
        _check(re.fullmatch(r"[0-9]{1,19}", value))
        value = int(value)
    return _id(value)


def _normalize(query, row):
    _check(type(row) is dict and row.get("symbol") == query.symbol)
    stamp = row.get("time")
    _check(type(stamp) is int and query.start_ms <= stamp <= query.end_ms)
    if query.route == INCOME:
        return IncomeSnapshotV1(
            query.symbol, _match(row.get("incomeType"), _INCOME_TYPE), _id(row.get("tranId")), stamp,
            _match(row.get("asset"), _ASSET), _amount(row.get("income"), signed=True),
            _trade_id(row.get("tradeId")),
        )
    side = _choice(row.get("side"), {"BUY", "SELL"})
    if query.route == USER_TRADES:
        return UserTradeSnapshotV1(
            query.symbol, _id(row.get("id")), _id(row.get("orderId")), stamp, side,
            _amount(row.get("price"), positive=True), _amount(row.get("qty"), positive=True),
            _amount(row.get("realizedPnl"), signed=True), _match(row.get("marginAsset", "USDT"), _ASSET),
            _amount(row.get("commission"), signed=True), _match(row.get("commissionAsset"), _ASSET),
        )
    updated = row.get("updateTime")
    _check(type(updated) is int and stamp <= updated <= 253_402_300_799_999)
    return HistoricalOrderSnapshotV1(
        query.symbol, _id(row.get("orderId")), stamp, updated, side,
        _choice(row.get("status"), _ORDER_STATUS), _choice(row.get("type"), _ORDER_TYPE),
        _amount(row.get("origQty")), _amount(row.get("executedQty")), _amount(row.get("avgPrice")),
    )


_TABLES = {
    USER_TRADES: ("user_trades", ("symbol", "trade_id"), UserTradeSnapshotV1),
    INCOME: ("income", ("symbol", "income_type", "transaction_id"), IncomeSnapshotV1),
    ALL_ORDERS: ("historical_orders", ("symbol", "order_id"), HistoricalOrderSnapshotV1),
}


class ExchangeHistoryStore:
    """One private database per exchange account, with a cursor per route and symbol."""

    def __init__(self, path: Path):
        self.path = Path(path).absolute()

    @staticmethod
    def _cursor(db, route, symbol):
        row = db.execute(
            """SELECT started_ms, next_ms, target_ms, probe_end_ms, income_page, paging_limit
               FROM history_cursors WHERE route=? AND symbol=?""", (route, symbol),
        ).fetchone()
        return _Cursor(*row) if row is not None else None

    @staticmethod
    def _upsert(db, route, observation, *, new_income_page):
        table, keys, _ = _TABLES[route]
        values = asdict(observation)
        identity = tuple(values[key] for key in keys)
        predicate = " AND ".join(f"{key}=?" for key in keys)
        prior = db.execute(f"SELECT * FROM {table} WHERE {predicate}", identity).fetchone()
        if prior is None:
            db.execute(
                f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' for _ in values)})",
                tuple(values.values()),
            )
            return
        _check(not new_income_page)
        if route == ALL_ORDERS and observation.updated_ms != prior["updated_ms"]:
            if observation.updated_ms > prior["updated_ms"]:
                _check(observation.time_ms == prior["time_ms"] and observation.side == prior["side"])
                changes = {key: value for key, value in values.items() if key not in keys}
                db.execute(
                    f"UPDATE {table} SET {', '.join(f'{key}=?' for key in changes)} WHERE {predicate}",
                    (*changes.values(), *identity),
                )
        else:
            _check(dict(prior) == values)

    def sync(self, transport, route, symbol, *, start_ms, through_ms, limit=200, max_pages=4, refresh_orders=False):
        """Advance a contiguous inclusive time watermark. Each verified page commits atomically."""
        utc_timestamp(through_ms)
        HistoryPage(route, symbol, start_ms, start_ms, limit)
        require(start_ms <= through_ms and type(max_pages) is int and 1 <= max_pages <= MAX_PAGES_PER_SYNC,
                "EXCHANGE_HISTORY_SYNC_INVALID")
        require(type(refresh_orders) is bool and (not refresh_orders or route == ALL_ORDERS),
                "EXCHANGE_HISTORY_SYNC_INVALID")
        stream = "order_refresh" if refresh_orders else route
        try:
            transport.require_history_approval(HistoryPage(route, symbol, through_ms, through_ms, limit))
        except SourceBlocked as exc:
            return HistorySyncV1(route, symbol, "EXCHANGE_HISTORY_UNAVAILABLE", 0, start_ms, exc.code)

        with review_db(self.path, APP_ID, schema=_SCHEMA) as db:
            cursor = self._cursor(db, stream, symbol)
        restart = cursor is None or (refresh_orders and cursor.next_ms > cursor.target_ms)
        current = _Cursor(start_ms, start_ms, through_ms) if restart else cursor
        require(start_ms == current.started_ms, "EXCHANGE_HISTORY_ORIGIN_MISMATCH")
        require(not refresh_orders or through_ms == current.target_ms, "EXCHANGE_HISTORY_REFRESH_WINDOW_MISMATCH")
        pages = 0
        while current.next_ms <= through_ms and pages < max_pages:
            first = current.next_ms
            last = min(through_ms, first + HISTORY_WINDOW_MS - 1, current.probe_end_ms or through_ms)
            query = HistoryPage(route, symbol, first, last, current.paging_limit or limit, current.income_page)
            try:
                raw = transport.history_page(query)
                pages += 1
                rows = tuple(_normalize(query, row) for row in raw)
                keys = _TABLES[route][1]
                _check(len({tuple(getattr(row, key) for key in keys) for row in rows}) == len(rows))
                complete_window = len(rows) < query.limit
                if not complete_window and first < last:
                    updated = _Cursor(start_ms, first, through_ms, first + (last - first) // 2)
                    rows = ()
                elif complete_window:
                    updated = _Cursor(start_ms, last + 1, through_ms)
                else:
                    require(route == INCOME and query.page < 1000, "EXCHANGE_HISTORY_DENSE_WINDOW")
                    updated = _Cursor(start_ms, first, through_ms, first, query.page + 1, query.limit)

                with review_db(self.path, APP_ID, schema=_SCHEMA) as db:
                    require(self._cursor(db, stream, symbol) == cursor, "EXCHANGE_HISTORY_CURSOR_CONFLICT")
                    for row in rows:
                        self._upsert(db, route, row, new_income_page=query.page > 1)
                    db.execute(
                        """INSERT INTO history_cursors VALUES (?,?,?,?,?,?,?,?)
                           ON CONFLICT(route, symbol) DO UPDATE SET started_ms=excluded.started_ms, next_ms=excluded.next_ms,
                           target_ms=excluded.target_ms, probe_end_ms=excluded.probe_end_ms, income_page=excluded.income_page,
                           paging_limit=excluded.paging_limit""",
                        (stream, symbol, current.started_ms, updated.next_ms, updated.target_ms, updated.probe_end_ms,
                         updated.income_page, updated.paging_limit),
                    )
                cursor = current = updated
            except SourceBlocked as exc:
                status = "RECONCILIATION_PARTIAL" if current.next_ms > start_ms else "EXCHANGE_HISTORY_UNAVAILABLE"
                return HistorySyncV1(route, symbol, status, pages, current.next_ms, exc.code)

        status = "SYNC_COMPLETE" if current.next_ms > through_ms else "RECONCILIATION_PARTIAL"
        return HistorySyncV1(route, symbol, status, pages, current.next_ms)

    def review(self, symbol, *, trade_ids, order_ids, income_ids, routes):
        """Read identity-linked rows and cursor coverage in one local SQLite snapshot."""
        if not self.path.exists() and not self.path.is_symlink():
            return {}, {}
        try:
            with review_db(self.path, APP_ID) as db:
                covered = {}
                results = {}
                selectors = {
                    USER_TRADES: [("trade_id=?", (value,)) for value in trade_ids] +
                    [("order_id=?", (value,)) for value in order_ids],
                    INCOME: [("(income_type=? AND transaction_id=?)", value) for value in income_ids],
                    ALL_ORDERS: [("order_id=?", (value,)) for value in order_ids],
                }
                for route in (USER_TRADES, INCOME, ALL_ORDERS):
                    if route not in routes:
                        continue
                    cursor = self._cursor(db, route, symbol)
                    if cursor is None:
                        continue
                    covered[route] = (cursor.started_ms, cursor.next_ms - 1)
                    table, _, contract = _TABLES[route]
                    if route == INCOME:
                        linked = set(trade_ids) | {row.trade_id for row in results.get(USER_TRADES, ())}
                        selectors[route] += [("trade_id=?", (value,)) for value in sorted(linked)]
                    elif route == ALL_ORDERS:
                        linked = {row.order_id for row in results.get(USER_TRADES, ())} - set(order_ids)
                        selectors[route] += [("order_id=?", (value,)) for value in sorted(linked)]
                    alternatives = selectors[route]
                    if alternatives:
                        predicate = " OR ".join(sql for sql, _ in alternatives)
                        params = tuple(value for _, values in alternatives for value in values)
                        result = db.execute(
                            f"SELECT * FROM {table} WHERE symbol=? AND ({predicate}) ORDER BY time_ms, {', '.join(_TABLES[route][1])}",
                            (symbol, *params),
                        )
                        results[route] = tuple(contract(**dict(row)) for row in result)
                return covered, results
        except FileNotFoundError:
            return {}, {}
