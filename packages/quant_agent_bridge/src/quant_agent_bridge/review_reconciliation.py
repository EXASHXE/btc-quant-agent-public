"""Read-only joins across human review, prospective outcomes, and exchange observations."""

import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Literal

from quant_core.exchange_history import (
    HistoricalOrderSnapshotV1,
    IncomeSnapshotV1,
    UserTradeSnapshotV1,
)
from quant_core.monitoring_contracts import utc_timestamp
from quant_core.prospective_scorecard import ProspectiveScorecard
from quant_transport.layer2 import ALL_ORDERS, HISTORY_ROUTES, INCOME, USER_TRADES
from quant_transport.routes import SourceBlocked, is_symbol

from ._primitives import BridgeError
from .review_privacy import redact_query, stable_id


@dataclass(frozen=True, slots=True)
class ReconciliationSummaryV1:
    episode_id: str
    symbol: str
    status: str
    exchange_history_status: str
    intended_action: bool
    journal_entry_ids: tuple[str, ...]
    manual_journal_notes: tuple[tuple[str, str], ...]
    hypothetical_mfe_mae_outcome: dict | None
    user_trades: tuple[UserTradeSnapshotV1, ...]
    income: tuple[IncomeSnapshotV1, ...]
    historical_orders: tuple[HistoricalOrderSnapshotV1, ...]
    realized_pnl: dict[str, str] | None
    fees: dict[str, str] | None
    funding: dict[str, str] | None
    exchange_coverage_ms: dict[str, tuple[int, int]]


def _ids(values):
    if type(values) not in (list, tuple) or len(values) > 100:
        raise BridgeError("RECONCILIATION_LINKS_INVALID")
    if any(type(value) is not int or not 0 <= value < 2**63 for value in values):
        raise BridgeError("RECONCILIATION_LINKS_INVALID")
    return tuple(sorted(set(values)))


def _income_ids(values):
    if type(values) not in (list, tuple) or len(values) > 100:
        raise BridgeError("RECONCILIATION_LINKS_INVALID")
    for pair in values:
        if (type(pair) not in (list, tuple) or len(pair) != 2 or type(pair[0]) is not str
                or not re.fullmatch(r"[A-Z][A-Z_]{1,39}", pair[0])):
            raise BridgeError("RECONCILIATION_LINKS_INVALID")
        _ids([pair[1]])
    return tuple(sorted({tuple(pair) for pair in values}))


def _accounting(trades, income, explicit_income_ids):
    pnl, fees, funding = (defaultdict(Decimal) for _ in range(3))
    pnl_income, fee_income = set(), set()
    ambiguous_pnl, ambiguous_fees = set(), set()
    with localcontext() as context:
        context.prec = 80
        for row in income:
            if row.income_type == "REALIZED_PNL":
                pnl[row.asset] += Decimal(row.amount)
                pnl_income.add((row.symbol, row.trade_id, row.asset))
            elif row.income_type == "COMMISSION":
                fees[row.asset] -= Decimal(row.amount)
                fee_income.add((row.symbol, row.trade_id, row.asset))
            elif row.income_type == "FUNDING_FEE" and (row.symbol, row.income_type, row.transaction_id) in explicit_income_ids:
                funding[row.asset] += Decimal(row.amount)
        for row in trades:
            if (row.symbol, row.trade_id, row.margin_asset) not in pnl_income:
                pnl[row.margin_asset] += Decimal(row.realized_pnl)
                if (row.symbol, None, row.margin_asset) in pnl_income:
                    ambiguous_pnl.add(row.margin_asset)
            if (row.symbol, row.trade_id, row.commission_asset) not in fee_income:
                fees[row.commission_asset] += Decimal(row.commission)
                if (row.symbol, None, row.commission_asset) in fee_income:
                    ambiguous_fees.add(row.commission_asset)
    totals = tuple({asset: format(values[asset], "f") for asset in sorted(values.keys() - ambiguous)} or None
                   for values, ambiguous in ((pnl, ambiguous_pnl), (fees, ambiguous_fees), (funding, set())))
    return totals, bool(ambiguous_pnl or ambiguous_fees)


def reconcile_review(*, episode_id, symbol, watchlist, journal, scorecard_path, exchange, transport=None,
                     journal_entry_id=None, sample_id=None, trade_ids=(), order_ids=(), income_ids=(),
                     through_ms=None):
    """Join verified local records by explicit IDs. Symbol alone never attributes a fill to an episode."""
    stable_id(episode_id)
    if not is_symbol(symbol):
        raise BridgeError("RECONCILIATION_SYMBOL_INVALID")
    trade_ids, order_ids, income_ids = _ids(trade_ids), _ids(order_ids), _income_ids(income_ids)
    if sample_id is not None:
        stable_id(sample_id, hashed=True)
    if journal_entry_id is not None:
        stable_id(journal_entry_id)
    if through_ms is not None:
        utc_timestamp(through_ms)

    history = watchlist.history(episode_id)
    if any(entry.symbol != symbol for entry in history):
        raise BridgeError("RECONCILIATION_SYMBOL_MISMATCH")
    intention = next((entry for entry in reversed(history) if entry.state == "INTENDED_ACTION"), None)
    if sample_id is None and history:
        for entry in reversed(history):
            assessment, _, _ = watchlist.details({"card_id": entry.source_card_id, "symbol": symbol})
            if assessment is not None and assessment.assessment_id == entry.assessment_id:
                sample_id = assessment.sample_id
                break
    hypothetical = (ProspectiveScorecard.read_hypothetical(scorecard_path, sample_id=sample_id, symbol=symbol)
                    if sample_id is not None else None)

    events = journal.list_events(missing_ok=True)
    journal_ids = {row["trade_id"] for row in events if row["linked_episode_id"] == episode_id and row["symbol"] == symbol}
    if journal_entry_id is not None:
        linked = [row for row in events if row["trade_id"] == journal_entry_id]
        if linked and any(row["symbol"] != symbol or row["linked_episode_id"] not in (None, episode_id) for row in linked):
            raise BridgeError("RECONCILIATION_JOURNAL_MISMATCH")
        if linked:
            journal_ids.add(journal_entry_id)
    notes = tuple((row["trade_id"], redact_query(row["note"])) for row in events
                  if row["trade_id"] in journal_ids and row["note"])

    try:
        routes = transport.history_scope(symbol) if transport is not None else frozenset()
    except (SourceBlocked, OSError, sqlite3.Error):
        routes = frozenset()
    coverage, observations = exchange.review(
        symbol, trade_ids=trade_ids, order_ids=order_ids, income_ids=income_ids, routes=routes,
    ) if routes else ({}, {})
    trades = observations.get(USER_TRADES, ())
    income = observations.get(INCOME, ())
    orders = observations.get(ALL_ORDERS, ())
    (realized, fees, funding), ambiguous_totals = _accounting(trades, income, {(symbol, kind, txn) for kind, txn in income_ids})
    observed_trades = {row.trade_id for row in trades}
    observed_orders = {row.order_id for row in orders}
    observed_income = {(row.income_type, row.transaction_id) for row in income}
    missing_link = (set(trade_ids) - observed_trades or set(order_ids) - observed_orders
                    or set(income_ids) - observed_income)
    complete = (coverage.keys() == HISTORY_ROUTES and through_ms is not None
                and all(start <= through_ms <= end for start, end in coverage.values())
                and bool(trades or income) and not missing_link and not ambiguous_totals)
    exchange_status = (
        "EXCHANGE_HISTORY_AVAILABLE" if complete else "RECONCILIATION_PARTIAL"
        if any(end >= start for start, end in coverage.values()) or trades or income or orders
        else "EXCHANGE_HISTORY_UNAVAILABLE"
    )
    status = ("RECONCILIATION_COMPLETE" if complete and journal_ids and hypothetical is not None
              and hypothetical["outcome_status"] != "PENDING" else "RECONCILIATION_PARTIAL")
    return ReconciliationSummaryV1(
        episode_id, symbol, status, exchange_status, intention is not None, tuple(sorted(journal_ids)), notes,
        hypothetical, trades, income, orders, realized, fees, funding, coverage,
    )


_WINDOW_DAYS = {"DAILY": 1, "WEEKLY": 7}
_MAX_REFERENCE_AGE_MS = 300_000
_REFERENCE_PRICE = re.compile(r"[0-9]{1,30}(?:\.[0-9]{1,30})?")


@dataclass(frozen=True, slots=True)
class FillReferenceV1:
    trade_id: int
    price: str
    observed_ms: int
    source_id: str


@dataclass(frozen=True, slots=True)
class ReviewWindowScopeV1:
    symbol: str
    trade_ids: tuple[int, ...] = ()
    order_ids: tuple[int, ...] = ()
    income_ids: tuple[tuple[str, int], ...] = ()
    sample_ids: tuple[str, ...] = ()
    fill_references: tuple[FillReferenceV1, ...] = ()


@dataclass(frozen=True, slots=True)
class ReviewWindowSummaryV1:
    window: Literal["DAILY", "WEEKLY"]
    start_ms: int
    end_ms: int
    exchange_history_status: str
    exchange_coverage_ms: dict[str, dict[str, tuple[int, int]]]
    realized_pnl: dict[str, str] | None
    fees: dict[str, str] | None
    funding: dict[str, str] | None
    slippage_bps: dict[str, str]
    slippage_references: dict[str, FillReferenceV1]
    exchange_trades: tuple[UserTradeSnapshotV1, ...]
    exchange_income: tuple[IncomeSnapshotV1, ...]
    exchange_orders: tuple[HistoricalOrderSnapshotV1, ...]
    manual_journal_events: tuple[dict, ...]
    hypothetical_scorecard: tuple[dict, ...]


def _slippage_bps(fill, reference):
    if (reference is None or type(reference.observed_ms) is not int
            or not 0 < reference.observed_ms <= fill.time_ms <= reference.observed_ms + _MAX_REFERENCE_AGE_MS
            or type(reference.price) is not str or _REFERENCE_PRICE.fullmatch(reference.price) is None
            or fill.side not in ("BUY", "SELL")):
        return "UNKNOWN"
    price = Decimal(reference.price)
    if price <= 0:
        return "UNKNOWN"
    with localcontext() as context:
        context.prec = 100
        direction = 1 if fill.side == "BUY" else -1
        return format((direction * (Decimal(fill.price) - price) / price * 10_000).quantize(Decimal("0.0001")), "f")


def review_window(*, window, end_ms, scopes, journal, exchange, transport=None, scorecard_path=None):
    """Review explicit local observations in a rolling UTC [start_ms, end_ms) window."""
    if (type(window) is not str or window not in _WINDOW_DAYS or type(scopes) not in (tuple, list)
            or not 1 <= len(scopes) <= 10):
        raise BridgeError("REVIEW_WINDOW_INVALID")
    end_utc = utc_timestamp(end_ms)
    start_ms = end_ms - _WINDOW_DAYS[window] * 86_400_000
    start_utc = utc_timestamp(start_ms)
    symbols, coverage, slippage, qualified_refs = set(), {}, {}, {}
    trades, income, orders, hypothetical = [], [], [], []
    explicit_income_ids = set()
    complete = True

    for scope in scopes:
        if (type(scope) is not ReviewWindowScopeV1 or not is_symbol(scope.symbol)
                or scope.symbol in symbols):
            raise BridgeError("REVIEW_WINDOW_SCOPE_INVALID")
        symbol = scope.symbol
        symbols.add(symbol)
        trade_ids, order_ids, income_ids = _ids(scope.trade_ids), _ids(scope.order_ids), _income_ids(scope.income_ids)
        if (type(scope.sample_ids) is not tuple or len(scope.sample_ids) > 100
                or type(scope.fill_references) is not tuple or len(scope.fill_references) > 100):
            raise BridgeError("REVIEW_WINDOW_SCOPE_INVALID")
        for sample_id in scope.sample_ids:
            stable_id(sample_id, hashed=True)
        references = {}
        for reference in scope.fill_references:
            if type(reference) is not FillReferenceV1:
                raise BridgeError("REVIEW_WINDOW_REFERENCE_INVALID")
            _ids([reference.trade_id])
            stable_id(reference.source_id, hashed=True)
            if reference.trade_id in references:
                raise BridgeError("REVIEW_WINDOW_REFERENCE_INVALID")
            references[reference.trade_id] = reference

        if scorecard_path is not None:
            for sample_id in sorted(set(scope.sample_ids)):
                row = ProspectiveScorecard.read_hypothetical(scorecard_path, sample_id=sample_id, symbol=symbol)
                if row is not None and row["completed_utc"] is not None and (
                    start_utc <= row["completed_utc"] < end_utc
                ):
                    hypothetical.append(row)

        try:
            routes = transport.history_scope(symbol) if transport is not None else frozenset()
        except (SourceBlocked, OSError, sqlite3.Error):
            routes = frozenset()
        covered, observations = exchange.review(
            symbol, trade_ids=trade_ids, order_ids=order_ids, income_ids=income_ids, routes=routes,
        ) if routes else ({}, {})
        coverage[symbol] = covered
        seen_trades = observations.get(USER_TRADES, ())
        seen_income = observations.get(INCOME, ())
        seen_orders = observations.get(ALL_ORDERS, ())
        window_trades = [row for row in seen_trades if start_ms <= row.time_ms < end_ms]
        window_income = [row for row in seen_income if start_ms <= row.time_ms < end_ms]
        window_orders = [row for row in seen_orders if start_ms <= row.time_ms < end_ms]
        if len(trades) + len(income) + len(orders) + len(window_trades) + len(window_income) + len(window_orders) > 10_000:
            raise BridgeError("REVIEW_WINDOW_OBSERVATION_LIMIT")

        trades.extend(window_trades)
        income.extend(window_income)
        orders.extend(window_orders)
        explicit_income_ids.update((symbol, kind, txn) for kind, txn in income_ids)
        for row in window_trades:
            fill_key = f"{symbol}:{row.trade_id}"
            reference = references.get(row.trade_id)
            slippage[fill_key] = _slippage_bps(row, reference)
            if slippage[fill_key] != "UNKNOWN":
                qualified_refs[fill_key] = reference
        complete &= (
            bool(trade_ids or order_ids or income_ids)
            and covered.keys() == HISTORY_ROUTES
            and all(left <= start_ms and end_ms - 1 <= right for left, right in covered.values())
            and set(trade_ids) <= {row.trade_id for row in seen_trades}
            and set(order_ids) <= {row.order_id for row in seen_orders}
            and set(income_ids) <= {(row.income_type, row.transaction_id) for row in seen_income}
        )

    (realized, fees, funding), ambiguous = _accounting(trades, income, explicit_income_ids)
    status = (
        "EXCHANGE_HISTORY_AVAILABLE" if complete and not ambiguous else "RECONCILIATION_PARTIAL"
        if any(right >= left for covered in coverage.values() for left, right in covered.values())
        or trades or income or orders else "EXCHANGE_HISTORY_UNAVAILABLE"
    )
    manual = tuple(row for row in journal.list_events(missing_ok=True)
                   if row["symbol"] in symbols and start_ms <= row["reported_venue_ms"] < end_ms
                   and row["recorded_wall_ms"] < end_ms)
    return ReviewWindowSummaryV1(window, start_ms, end_ms, status, coverage, realized, fees, funding, slippage,
                                 qualified_refs, tuple(trades), tuple(income), tuple(orders), manual, tuple(hypothetical))
