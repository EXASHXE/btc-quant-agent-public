"""Read-only Stage 8 composition facade over AgentFacade, QACS, and QMTJ stores."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .account_model import (
    CONTRACT_ID,
    LAYER2_LIVE_AUTHORIZED,
    RADAR_SYMBOLS,
    SHA256_RE,
    SYNTHETIC_ACCOUNT_BANNER,
    SYNTHETIC_MARKET_BANNER,
    require_positive_epoch_ms,
    unconfigured_policy,
)
from .account_overlay import compute_account_overlay, compute_portfolio_summary
from .account_store import AccountSnapshotStore, load_account_risk_policy
from .facade import AgentFacade, BridgeError, card_evidence, source_as_of
from .manual_journal import (
    CAUSALITY_CLAIM,
    LINKAGE_TYPES,
    PROVENANCE,
    TRADE_ID_RE,
    ManualTradeJournal,
)

_OVERLAY_ARG_KEYS = frozenset({"mode", "symbol", "card_id", "snapshot_id", "include_open_orders"})
_JOURNAL_ARG_KEYS = frozenset(
    {
        "kind",
        "symbol",
        "trade_id",
        "card_id",
        "linkage_type",
        "evidence_filter",
        "limit",
        "before_ms",
        "include_note",
    }
)
_MARKET_CONTEXT_ARG_KEYS = frozenset({"symbol", "card_id"})
_RADAR_ORDER = ("BTCUSDT", "ETHUSDT", "SOLUSDT")


class Stage8Facade:
    """Strictly read-only Stage 8 facade with zero Layer 3 capabilities and locked Layer 2."""

    def __init__(
        self,
        state: Path | str,
        *,
        facade: AgentFacade | None = None,
        account_db_path: Path | str | None = None,
        journal_db_path: Path | str | None = None,
        policy_path: Path | str | None = None,
        market_context_query: Callable[..., dict[str, Any]] | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self.state = Path(state).absolute()
        self.layer2_live_authorized: bool = LAYER2_LIVE_AUTHORIZED
        self.facade = facade if facade is not None else AgentFacade(self.state)
        self.account_store = AccountSnapshotStore(
            account_db_path if account_db_path is not None else self.state
        )
        self.journal = ManualTradeJournal(
            journal_db_path if journal_db_path is not None else self.state,
            decision_db_path=self.facade.reader.path,
        )
        self.policy_path = Path(policy_path).absolute() if policy_path is not None else None
        self._market_context_query = market_context_query
        self._clock_ms = clock_ms or (lambda: max(1, time.time_ns() // 1_000_000))

    def _now_ms(self) -> int:
        now = self._clock_ms()
        require_positive_epoch_ms(now, nullable=False, error_code="INTERNAL_REDACTED")
        return now

    def _load_policy(self) -> dict[str, Any]:
        if self.policy_path is None:
            return unconfigured_policy()
        return load_account_risk_policy(self.policy_path)

    @staticmethod
    def _envelope(
        *,
        tool: str,
        status: str,
        market_lane: str,
        account_lane: str,
        journal_lane: str,
        banners: list[str],
        query_wall_ms: int,
        card_evaluated_ms: int | None,
        market_source_as_of_ms: int | None,
        account_venue_update_ms: int | None,
        account_captured_local_ms: int | None,
        account_age_ms: int | str,
        account_freshness_status: str,
        deterministic_facts: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "contract_id": CONTRACT_ID,
            "tool": tool,
            "status": status,
            "provenance": {
                "market_lane": market_lane,
                "account_lane": account_lane,
                "journal_lane": journal_lane,
                "provenance_banners": banners,
            },
            "timestamps": {
                "query_wall_ms": query_wall_ms,
                "card_evaluated_ms": card_evaluated_ms,
                "market_source_as_of_ms": market_source_as_of_ms,
                "account_venue_update_ms": account_venue_update_ms,
                "account_captured_local_ms": account_captured_local_ms,
            },
            "freshness": {
                "market_currentness": "UNKNOWN",
                "account_age_ms": account_age_ms,
                "account_freshness_status": account_freshness_status,
            },
            "deterministic_facts": deterministic_facts,
            "safety_invariants": {
                "layer3_trade_enabled": False,
                "can_upgrade_market_status": False,
                "manual_attribution_is_causal": False,
                "manual_verification_required": True,
            },
        }

    def account_overlay(self, args: dict[str, Any]) -> dict[str, Any]:
        """Read-only quant_account_overlay handler (no policy_overrides allowed)."""
        if type(args) is not dict or not (set(args) <= _OVERLAY_ARG_KEYS):
            raise BridgeError("INVALID_ARGUMENT")
        mode = args.get("mode")
        if mode not in {"portfolio_summary", "card_overlay"}:
            raise BridgeError("INVALID_ARGUMENT")

        symbol = args.get("symbol")
        card_id = args.get("card_id")
        snapshot_id = args.get("snapshot_id")
        include_open_orders = args.get("include_open_orders", True)

        if type(include_open_orders) is not bool:
            raise BridgeError("INVALID_ARGUMENT")
        if symbol is not None and (type(symbol) is not str or symbol not in RADAR_SYMBOLS):
            raise BridgeError("INVALID_ARGUMENT")
        if card_id is not None and (type(card_id) is not str or not SHA256_RE.fullmatch(card_id)):
            raise BridgeError("INVALID_ARGUMENT")
        if snapshot_id is not None and (
            type(snapshot_id) is not str or not SHA256_RE.fullmatch(snapshot_id)
        ):
            raise BridgeError("INVALID_ARGUMENT")
        if mode == "card_overlay" and card_id is None and symbol is None:
            raise BridgeError("INVALID_ARGUMENT")

        policy = self._load_policy()
        snapshot = (
            self.account_store.get(snapshot_id)
            if snapshot_id is not None
            else self.account_store.latest()
        )
        if (
            snapshot["provenance"]["source_lane"] == "LAYER2_READONLY_SNAPSHOT"
            and not self.layer2_live_authorized
        ):
            raise BridgeError("ACCOUNT_LAYER2_NOT_AUTHORIZED")

        now_ms = self._now_ms()
        banners: list[str] = []
        if snapshot["provenance"]["source_lane"] == "SYNTHETIC_FIXTURE":
            banners.append(SYNTHETIC_ACCOUNT_BANNER)

        if mode == "portfolio_summary":
            summary = compute_portfolio_summary(
                snapshot, now_ms, policy, include_open_orders=include_open_orders
            )
            anchor = summary["account_snapshot_anchor"]
            status = (
                "DEGRADED"
                if anchor["snapshot_freshness_status"]
                in {
                    "STALE_EXCEEDS_CONFIGURED_THRESHOLD",
                    "UNKNOWN_MISSING_VENUE_TIMESTAMP",
                    "UNKNOWN_CLOCK_SKEW",
                }
                else "OK"
            )
            return self._envelope(
                tool="quant_account_overlay",
                status=status,
                market_lane="UNAVAILABLE",
                account_lane=snapshot["provenance"]["source_lane"],
                journal_lane="UNAVAILABLE",
                banners=banners,
                query_wall_ms=now_ms,
                card_evaluated_ms=None,
                market_source_as_of_ms=None,
                account_venue_update_ms=snapshot["venue_update_ms"],
                account_captured_local_ms=snapshot["captured_local_ms"],
                account_age_ms=anchor["snapshot_age_ms"],
                account_freshness_status=anchor["snapshot_freshness_status"],
                deterministic_facts={
                    "mode": "portfolio_summary",
                    "overlay": None,
                    "portfolio_summary": summary,
                },
            )

        if card_id is not None:
            card = self.facade.card_detail(card_id)
            if symbol is not None and card["symbol"] != symbol:
                raise BridgeError("NOT_FOUND")
        else:
            latest = self.facade.latest_cards(symbol)
            if not latest:
                raise BridgeError("NOT_FOUND")
            card = latest[0]

        mkt_lane = card_evidence(card)
        if mkt_lane == "SYNTHETIC":
            banners.append(SYNTHETIC_MARKET_BANNER)
        overlay = compute_account_overlay(card, snapshot, policy, now_ms)
        anchor = overlay["account_snapshot_anchor"]
        status = "DEGRADED" if overlay["suitability_status"] in {"ACCOUNT_STALE", "ACCOUNT_UNAVAILABLE"} else "OK"

        return self._envelope(
            tool="quant_account_overlay",
            status=status,
            market_lane=mkt_lane,
            account_lane=snapshot["provenance"]["source_lane"],
            journal_lane="UNAVAILABLE",
            banners=banners,
            query_wall_ms=now_ms,
            card_evaluated_ms=card["evaluated_ms"],
            market_source_as_of_ms=source_as_of(card),
            account_venue_update_ms=snapshot["venue_update_ms"],
            account_captured_local_ms=snapshot["captured_local_ms"],
            account_age_ms=anchor["snapshot_age_ms"],
            account_freshness_status=anchor["snapshot_freshness_status"],
            deterministic_facts={
                "mode": "card_overlay",
                "overlay": overlay,
                "portfolio_summary": None,
            },
        )

    def manual_journal(self, args: dict[str, Any]) -> dict[str, Any]:
        """Read-only quant_manual_journal handler with strict note wrapping."""
        if type(args) is not dict or not (set(args) <= _JOURNAL_ARG_KEYS):
            raise BridgeError("INVALID_ARGUMENT")
        kind = args.get("kind")
        if kind not in {"recent", "trade_detail", "by_card", "summary"}:
            raise BridgeError("INVALID_ARGUMENT")

        symbol = args.get("symbol")
        if symbol is not None and (type(symbol) is not str or symbol not in RADAR_SYMBOLS):
            raise BridgeError("INVALID_ARGUMENT")

        trade_id = args.get("trade_id")
        if trade_id is not None and (type(trade_id) is not str or not TRADE_ID_RE.fullmatch(trade_id)):
            raise BridgeError("INVALID_ARGUMENT")

        card_id = args.get("card_id")
        if card_id is not None and (type(card_id) is not str or not SHA256_RE.fullmatch(card_id)):
            raise BridgeError("INVALID_ARGUMENT")

        linkage_type = args.get("linkage_type")
        if linkage_type is not None and linkage_type not in LINKAGE_TYPES:
            raise BridgeError("INVALID_ARGUMENT")

        evidence_filter = args.get("evidence_filter", "ALL")
        if evidence_filter not in {"GENUINE", "SYNTHETIC", "UNLINKED", "ALL"}:
            raise BridgeError("INVALID_ARGUMENT")

        limit = args.get("limit", 10)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise BridgeError("INVALID_ARGUMENT")

        before_ms = args.get("before_ms")
        if before_ms is not None:
            require_positive_epoch_ms(before_ms, nullable=False, error_code="INVALID_ARGUMENT")

        include_note = args.get("include_note", False)
        if type(include_note) is not bool:
            raise BridgeError("INVALID_ARGUMENT")
        if include_note and kind != "trade_detail":
            raise BridgeError("INVALID_ARGUMENT")

        result = self.journal.query(
            kind=kind,
            symbol=symbol,
            trade_id=trade_id,
            card_id=card_id,
            linkage_type=linkage_type,
            evidence_filter=evidence_filter,
            limit=limit,
            before_ms=before_ms,
            include_note=include_note,
        )

        trades = result["trades"]
        lanes = {t["linked_card_evidence"] for t in trades}
        if lanes == {"GENUINE"}:
            mkt_lane = "GENUINE"
        elif lanes == {"SYNTHETIC"}:
            mkt_lane = "SYNTHETIC"
        elif "GENUINE" in lanes and "SYNTHETIC" in lanes:
            mkt_lane = "GENUINE"
        else:
            mkt_lane = "UNAVAILABLE"

        banners: list[str] = []
        if "SYNTHETIC" in lanes:
            banners.append(SYNTHETIC_MARKET_BANNER)

        return self._envelope(
            tool="quant_manual_journal",
            status="OK",
            market_lane=mkt_lane,
            account_lane="UNAVAILABLE",
            journal_lane=PROVENANCE,
            banners=banners,
            query_wall_ms=self._now_ms(),
            card_evaluated_ms=None,
            market_source_as_of_ms=None,
            account_venue_update_ms=None,
            account_captured_local_ms=None,
            account_age_ms="UNKNOWN",
            account_freshness_status="UNAVAILABLE",
            deterministic_facts={
                "kind": result["kind"],
                "provenance": PROVENANCE,
                "causality_claim": CAUSALITY_CLAIM,
                "trades": trades,
                "events": result["events"],
                "summary_by_evidence_lane": result["summary_by_evidence_lane"],
            },
        )

    def _call_market_context(
        self,
        *,
        symbol: str | None = None,
        card_id: str | None = None,
    ) -> dict[str, Any]:
        if self._market_context_query is not None:
            return self._market_context_query(kind="market_context", symbol=symbol, card_id=card_id)
        return self.facade.query("market_context", symbol=symbol, card_id=card_id)

    def market_context(self, args: dict[str, Any]) -> dict[str, Any]:
        """Stateless thin delegation hook over S6 AgentFacade.query(kind='market_context')."""
        if type(args) is not dict or not (set(args) <= _MARKET_CONTEXT_ARG_KEYS):
            raise BridgeError("INVALID_ARGUMENT")
        symbol = args.get("symbol")
        card_id = args.get("card_id")
        if symbol is not None and card_id is not None:
            raise BridgeError("INVALID_ARGUMENT")
        if symbol is not None and (type(symbol) is not str or symbol not in RADAR_SYMBOLS):
            raise BridgeError("INVALID_ARGUMENT")
        if card_id is not None and (type(card_id) is not str or not SHA256_RE.fullmatch(card_id)):
            raise BridgeError("INVALID_ARGUMENT")

        if symbol is not None:
            items = [self._call_market_context(symbol=symbol)]
        elif card_id is not None:
            items = [self._call_market_context(card_id=card_id)]
        else:
            items = []
            for sym in _RADAR_ORDER:
                try:
                    items.append(self._call_market_context(symbol=sym))
                except BridgeError as exc:
                    if exc.code == "NOT_FOUND":
                        continue
                    raise
            if not items:
                raise BridgeError("NOT_FOUND")

        all_clean = all(item.get("reason") == "" for item in items)
        status = "OK" if all_clean else "DEGRADED"
        as_of_candidates = [
            item["as_of_ms"]
            for item in items
            if type(item.get("as_of_ms")) is int and item["as_of_ms"] > 0
        ]
        market_source_ms = max(as_of_candidates) if as_of_candidates else None

        card_eval_ms: int | None = None
        card_lanes: set[str] = set()
        for item in items:
            cid = item.get("card_id")
            if type(cid) is str and SHA256_RE.fullmatch(cid) and self.facade.reader.path.exists():
                stored = self.facade.reader.card(cid)
                if stored is not None:
                    card_lanes.add(card_evidence(stored))
                    ev_ms = stored.get("evaluated_ms")
                    if type(ev_ms) is int and (card_eval_ms is None or ev_ms > card_eval_ms):
                        card_eval_ms = ev_ms
            ctx = item.get("context")
            if type(ctx) is dict and ctx.get("basis") == "SYNTHETIC":
                card_lanes.add("SYNTHETIC")

        if "GENUINE" in card_lanes:
            mkt_lane = "GENUINE"
        elif "SYNTHETIC" in card_lanes:
            mkt_lane = "SYNTHETIC"
        else:
            mkt_lane = "UNAVAILABLE"

        banners = [SYNTHETIC_MARKET_BANNER] if "SYNTHETIC" in card_lanes else []

        return self._envelope(
            tool="quant_market_context",
            status=status,
            market_lane=mkt_lane,
            account_lane="UNAVAILABLE",
            journal_lane="UNAVAILABLE",
            banners=banners,
            query_wall_ms=self._now_ms(),
            card_evaluated_ms=card_eval_ms,
            market_source_as_of_ms=market_source_ms,
            account_venue_update_ms=None,
            account_captured_local_ms=None,
            account_age_ms="UNKNOWN",
            account_freshness_status="UNAVAILABLE",
            deterministic_facts={
                "canonical_reader": "quant_agent_bridge.context_reader",
                "items": items,
            },
        )
