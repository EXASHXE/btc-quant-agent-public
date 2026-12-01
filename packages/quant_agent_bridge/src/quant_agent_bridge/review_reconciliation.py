"""Read-only joins across human review, prospective outcomes, and exchange observations."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, localcontext
import re
import sqlite3

from quant_core.exchange_history import HistoricalOrderSnapshotV1, IncomeSnapshotV1, UserTradeSnapshotV1
from quant_core.monitoring_contracts import utc_timestamp
from quant_core.prospective_scorecard import ProspectiveScorecard
from quant_transport.layer2 import ALL_ORDERS, HISTORY_ROUTES, INCOME, USER_TRADES
from quant_transport.routes import SourceBlocked, is_symbol

from .facade import BridgeError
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
                pnl_income.add((row.trade_id, row.asset))
            elif row.income_type == "COMMISSION":
                fees[row.asset] -= Decimal(row.amount)
                fee_income.add((row.trade_id, row.asset))
            elif row.income_type == "FUNDING_FEE" and (row.income_type, row.transaction_id) in explicit_income_ids:
                funding[row.asset] += Decimal(row.amount)
        for row in trades:
            if (row.trade_id, row.margin_asset) not in pnl_income:
                pnl[row.margin_asset] += Decimal(row.realized_pnl)
                if (None, row.margin_asset) in pnl_income:
                    ambiguous_pnl.add(row.margin_asset)
            if (row.trade_id, row.commission_asset) not in fee_income:
                fees[row.commission_asset] += Decimal(row.commission)
                if (None, row.commission_asset) in fee_income:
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
    (realized, fees, funding), ambiguous_totals = _accounting(trades, income, frozenset(income_ids))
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
