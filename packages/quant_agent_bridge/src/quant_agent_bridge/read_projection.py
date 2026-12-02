"""Shared read projection helpers and a recipient-bound local private view."""

from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
import re
import sqlite3

from quant_core.account_context import AccountContextCache
from quant_core.exchange_history import ExchangeHistoryStore
from quant_core.review_storage import review_db
from quant_transport.budget import boot_id
from quant_transport.layer2 import Layer2Policy, Layer2Transport
from quant_transport.layer2_store import Layer2Store
from quant_transport.routes import SourceBlocked, is_symbol
from quant_transport.scope import absolute_path

HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_PRIVATE_ROWS = 50


def positive_timestamp(value):
    return type(value) is int and value > 0


def source_as_of(card):
    stamp = (card.get("evaluation_receipt") or {}).get("source_published_venue_ms")
    return stamp if positive_timestamp(stamp) else None


def sha256_text(value):
    return isinstance(value, str) and HEX_DIGEST.fullmatch(value) is not None


def market_lane(lanes):
    return next((lane for lane in ("GENUINE", "SYNTHETIC") if lane in lanes), "UNAVAILABLE")


class PrivateReadProjectionV1:
    """Compose approved local stores for an authenticated recipient supplied by the caller.

    Configure paths, recipient and approval in trusted local code. The caller passes the
    authenticated principal from ingress, never a recipient asserted by the request body.
    """

    def __init__(self, *, authorized_recipient, account_cache_path, exchange_history_path,
                 manual_journal_path, watchlist_path, scorecard_path, trade_memory_path,
                 layer2_policy=None, clock=None, boot=None):
        from .facade import BridgeError
        from .manual_journal import ManualTradeJournal
        from .opportunity_watchlist import OpportunityWatchlist
        from .trade_memory import TradeMemory

        if type(authorized_recipient) is not str or not authorized_recipient.strip():
            raise BridgeError("PRIVATE_READ_RECIPIENT_REQUIRED")
        paths = tuple(absolute_path(str(Path(path).absolute())) for path in (
            account_cache_path, exchange_history_path, manual_journal_path,
            watchlist_path, scorecard_path, trade_memory_path,
        ))
        if len(set(paths)) != len(paths) or paths[2].suffix != ".sqlite":
            raise BridgeError("PRIVATE_READ_STORE_PATHS")
        account, history, journal, watchlist, self.scorecard_path, memory = paths
        self._recipient = authorized_recipient
        self.journal = ManualTradeJournal(journal)
        self.watchlist = OpportunityWatchlist(watchlist)
        self.memory = TradeMemory(memory)
        self.exchange = ExchangeHistoryStore(history)
        self._layer2 = Layer2Transport(
            layer2_policy if layer2_policy is not None else Layer2Policy(),
            Layer2Store(account), clock=clock, boot=boot,
        )

    def _read_account(self, symbol):
        layer2 = self._layer2
        stamp = layer2.clock.sample()
        try:
            approval = layer2.policy.require_approval(stamp.wall_ms)
            if symbol not in approval.symbols:
                raise SourceBlocked("LAYER2_NOT_AUTHORIZED")
            if not _present(layer2.store.path):
                raise SourceBlocked("LAYER2_SNAPSHOT_UNAVAILABLE")
            snapshot = AccountContextCache(layer2.store).read(
                approval, layer2.clock, layer2.boot if layer2.boot is not None else boot_id(),
            )
        except SourceBlocked as exc:
            return {"status": "UNAVAILABLE", "reason": exc.code, "positions": ()}
        except (OSError, sqlite3.Error):
            return {"status": "UNAVAILABLE", "reason": "LAYER2_SNAPSHOT_UNAVAILABLE", "positions": ()}
        status = snapshot.context.status
        return {
            "status": status,
            "reason": "LAYER2_SNAPSHOT_STALE" if status == "STALE" else None,
            "captured_utc": snapshot.context.as_of_utc,
            "positions": tuple(asdict(row) for row in snapshot.positions
                               if row.symbol == symbol and status == "FRESH"),
        }

    def read(self, *, authenticated_recipient, episode_id, symbol, journal_entry_id=None, sample_id=None,
             trade_ids=(), order_ids=(), income_ids=(), through_ms=None, limit=10):
        """Read one stable-ID review with bounded recent watchlist and memory rows for the symbol."""
        from .facade import BridgeError
        from .manual_journal import QMTJ_APP_ID
        from .review_reconciliation import reconcile_review

        if type(authenticated_recipient) is not str or authenticated_recipient != self._recipient:
            raise BridgeError("PRIVATE_READ_RECIPIENT_UNAUTHORIZED")
        if not is_symbol(symbol) or type(limit) is not int or not 1 <= limit <= MAX_PRIVATE_ROWS:
            raise BridgeError("PRIVATE_READ_ARGUMENT")
        journal_present = _present(self.journal.path)
        # The legacy reader still verifies the entire journal chain before projecting stable IDs.
        with review_db(self.journal.path, QMTJ_APP_ID) if journal_present else nullcontext():
            result = reconcile_review(
                episode_id=episode_id, symbol=symbol, watchlist=self.watchlist, journal=self.journal,
                scorecard_path=self.scorecard_path, exchange=self.exchange, transport=self._layer2,
                journal_entry_id=journal_entry_id, sample_id=sample_id, trade_ids=trade_ids,
                order_ids=order_ids, income_ids=income_ids, through_ms=through_ms,
            )

        watchlist = self.watchlist.entries(symbol=symbol, limit=limit)
        memories = self.memory.retrieve(symbol=symbol, limit=limit)
        sources = {
            "journal_entry_ids": result.journal_entry_ids[:limit],
            "user_trades": tuple(asdict(row) for row in result.user_trades[:limit]),
            "income": tuple(asdict(row) for row in result.income[:limit]),
            "historical_orders": tuple(asdict(row) for row in result.historical_orders[:limit]),
        }
        totals = {"realized_pnl": result.realized_pnl, "fees": result.fees, "funding": result.funding}
        omitted_totals = tuple(name for name, amounts in totals.items() if amounts is not None and len(amounts) > limit)
        for name in omitted_totals:
            totals[name] = None
        truncated = tuple(name for name, records in (
            ("journal_entry_ids", result.journal_entry_ids), ("user_trades", result.user_trades),
            ("income", result.income), ("historical_orders", result.historical_orders),
        ) if len(records) > limit)
        return {
            "schema": "PRIVATE_READ_PROJECTION_V1",
            "episode_id": result.episode_id,
            "symbol": result.symbol,
            "account_cache": self._read_account(symbol),
            "reconciliation_status": result.status,
            "exchange_history_status": result.exchange_history_status,
            "exchange_coverage_ms": result.exchange_coverage_ms,
            "intended_action": result.intended_action,
            "hypothetical_mfe_mae_outcome": result.hypothetical_mfe_mae_outcome,
            "watchlist": tuple({"episode_id": row.episode_id, "source_card_id": row.source_card_id,
                                "assessment_id": row.assessment_id, "state": row.state} for row in watchlist),
            "trade_memory": tuple({"memory_id": row.memory_id, "category": row.category,
                                   "linked_episode_id": row.linked_episode_id,
                                   "linked_journal_id": row.linked_journal_id} for row in memories),
            "truncated_sources": truncated,
            "omitted_totals": omitted_totals,
            **sources,
            **totals,
        }


def _present(path):
    return path.exists() or path.is_symlink()
