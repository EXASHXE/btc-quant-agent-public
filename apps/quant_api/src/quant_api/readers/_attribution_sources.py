"""Read-only SQLite loaders for scorecard lanes, manual trade journal, exchange history, and card-episode links."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant_core.exchange_history import APP_ID as EXCHANGE_HISTORY_APP_ID
from quant_core.shadow_v2 import (
    SHADOW_OBSERVATIONS_TABLE,
    compute_shadow_payload_sha256,
)
from quant_transport.sqlite_util import open_readonly_sqlite, sqlite_table_exists

from ..agent.fencing import sanitize_text
from ..schemas import amount
from . import READ_ERRORS, source

MANUAL_JOURNAL_APP_ID = 0x514D544A


def _read_scorecard_lanes(config, *, symbol: str | None = None, strategy_id: str | None = None):
    baseline: list[dict[str, Any]] = []
    shadow_v2: list[dict[str, Any]] = []
    reconciled_trades: list[dict[str, Any]] = []
    try:
        with source(config, "prospective_scorecard") as db:
            rows = db.execute(
                """SELECT sample_id,symbol,tick_utc,source_card_id,strategy_id,market_status,
                          direction,entry_price,invalidation_price,target_price,eligibility_reason,
                          outcome_status,completed_utc,mfe_bps,mae_bps,hypothetical_net_return_bps,outcome_basis
                   FROM prospective_signals_and_outcomes
                   WHERE eligibility_reason<>'W2C_SHADOW_SIGNAL'
                     AND (? IS NULL OR symbol=?)
                     AND (? IS NULL OR strategy_id=?)
                   ORDER BY created_utc DESC LIMIT 200""",
                (symbol, symbol, strategy_id, strategy_id),
            ).fetchall()
            for r in rows:
                baseline.append(
                    {
                        "sample_id": r["sample_id"],
                        "symbol": r["symbol"],
                        "source_card_id": r["source_card_id"],
                        "strategy_id": r["strategy_id"],
                        "market_status": r["market_status"],
                        "direction": r["direction"],
                        "entry_price": amount(r["entry_price"]),
                        "invalidation_price": amount(r["invalidation_price"]),
                        "target_price": amount(r["target_price"]),
                        "outcome_status": r["outcome_status"],
                        "completed_utc": r["completed_utc"],
                        "mfe_bps": amount(r["mfe_bps"]),
                        "mae_bps": amount(r["mae_bps"]),
                        "hypothetical_net_return_bps": amount(r["hypothetical_net_return_bps"]),
                        "outcome_basis": r["outcome_basis"],
                    }
                )

            if sqlite_table_exists(db, SHADOW_OBSERVATIONS_TABLE):
                srows = db.execute(
                    f"""SELECT * FROM {SHADOW_OBSERVATIONS_TABLE}
                        WHERE (? IS NULL OR symbol=?)
                          AND (? IS NULL OR strategy_id=?)
                        ORDER BY cycle_ms DESC, revision DESC LIMIT 200""",
                    (symbol, symbol, strategy_id, strategy_id),
                ).fetchall()
                for sr in srows:
                    data = dict(sr)
                    if compute_shadow_payload_sha256(data) != data["payload_sha256"]:
                        raise ValueError("SHADOW_OBSERVATION_DIGEST")
                    shadow_v2.append(
                        {
                            "observation_id": data["observation_id"],
                            "episode_id": data["episode_id"],
                            "revision": data["revision"],
                            "symbol": data["symbol"],
                            "strategy_id": data["strategy_id"],
                            "strategy_version": data["strategy_version"],
                            "spec_sha256": data["spec_sha256"],
                            "observation_mode": data["observation_mode"],
                            "decision_kind": data["decision_kind"],
                            "direction": data["direction"],
                            "entry_price": amount(data["entry_price"]),
                            "stop_price": amount(data["stop_price"]),
                            "exit_policy": (
                                json.loads(data["exit_policy_json"])
                                if data["exit_policy_json"] is not None
                                else None
                            ),
                            "execution_hint": (
                                json.loads(data["execution_hint_json"])
                                if data["execution_hint_json"] is not None
                                else None
                            ),
                            "batch_sync_count": data["batch_sync_count"],
                            "outcome_status": data["outcome_status"],
                            "completed_ms": data["completed_ms"],
                            "mfe_bps": amount(data["mfe_bps"]),
                            "mae_bps": amount(data["mae_bps"]),
                            "hypothetical_net_return_bps": amount(
                                data["hypothetical_net_return_bps"]
                            ),
                            "outcome_basis": data["outcome_basis"],
                        }
                    )

            trows = db.execute(
                """SELECT trade_id,linked_sample_id,symbol,side,entry_utc,exit_utc,
                          realized_net_pnl_usdt,source
                   FROM actual_trades_reconciliation
                   WHERE (? IS NULL OR symbol=?)
                   ORDER BY exit_utc DESC LIMIT 200""",
                (symbol, symbol),
            ).fetchall()
            for tr in trows:
                reconciled_trades.append(
                    {
                        "trade_id": tr["trade_id"],
                        "linked_sample_id": tr["linked_sample_id"],
                        "symbol": tr["symbol"],
                        "side": tr["side"],
                        "entry_utc": tr["entry_utc"],
                        "exit_utc": tr["exit_utc"],
                        "realized_net_pnl_usdt": amount(tr["realized_net_pnl_usdt"]),
                        "source": tr["source"],
                    }
                )
        return "AVAILABLE", baseline, shadow_v2, reconciled_trades
    except READ_ERRORS:
        return "UNAVAILABLE", [], [], []


def _read_manual_journal(
    config,
    *,
    symbol: str | None = None,
    episode_id: str | None = None,
    limit: int = 100,
) -> tuple[str, list[dict[str, Any]]]:
    path = config.state_root / "operator/manual_trade_journal.sqlite"
    if not path.exists():
        return "UNAVAILABLE", []
    try:
        with open_readonly_sqlite(
            path,
            app_id=MANUAL_JOURNAL_APP_ID,
            user_version=1,
            require_delete_journal=True,
            row_factory=sqlite3.Row,
            timeout=1,
            begin=True,
        ) as db:
            rows = db.execute(
                """SELECT seq,event_id,trade_id,event_kind,symbol,linked_card_id,
                          linked_episode_id,linkage_type,reported_venue_ms,payload
                   FROM trade_events
                   WHERE (? IS NULL OR symbol=?)
                     AND (? IS NULL OR linked_episode_id=?)
                   ORDER BY reported_venue_ms DESC, seq DESC LIMIT ?""",
                (symbol, symbol, episode_id, episode_id, limit),
            ).fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            payload = json.loads(r["payload"])
            raw_note = payload.get("note", "")
            items.append(
                {
                    "event_id": r["event_id"],
                    "trade_id": r["trade_id"],
                    "event_kind": r["event_kind"],
                    "symbol": r["symbol"],
                    "direction": payload.get("direction"),
                    "linked_card_id": r["linked_card_id"],
                    "linked_episode_id": r["linked_episode_id"],
                    "linkage_type": r["linkage_type"],
                    "rule_adherence_tag": payload.get("rule_adherence_tag"),
                    "reported_venue_ms": r["reported_venue_ms"],
                    "entry_price": amount(payload.get("entry_price")),
                    "exit_price": amount(payload.get("exit_price")),
                    "realized_pnl_usdt": amount(payload.get("realized_pnl_usdt")),
                    "fees_usdt": amount(payload.get("fees_usdt")),
                    "funding_usdt": amount(payload.get("funding_usdt")),
                    "note": sanitize_text(raw_note, max_len=500),
                }
            )
        return "AVAILABLE", items
    except READ_ERRORS:
        return "UNAVAILABLE", []


def _read_exchange_history(
    config, *, symbol: str | None = None, limit: int = 200
) -> tuple[str, dict[str, Any]]:
    candidates: tuple[Path, ...] = (
        config.state_root / "operator/exchange_history.sqlite",
        config.state_root / "radar/exchange_history.sqlite",
    )
    path = next((p for p in candidates if p.exists()), None)
    if path is None:
        return "UNAVAILABLE", {
            "status": "UNAVAILABLE",
            "trade_count": 0,
            "realized_pnl_by_asset": {},
            "fees_by_asset": {},
            "funding_by_asset": {},
            "trades": [],
        }
    try:
        with open_readonly_sqlite(
            path,
            app_id=EXCHANGE_HISTORY_APP_ID,
            require_delete_journal=True,
            row_factory=sqlite3.Row,
            timeout=1,
            begin=True,
        ) as db:
            trows = db.execute(
                """SELECT symbol,trade_id,order_id,time_ms,side,price,quantity,
                          realized_pnl,margin_asset,commission,commission_asset
                   FROM user_trades
                   WHERE (? IS NULL OR symbol=?)
                   ORDER BY time_ms DESC LIMIT ?""",
                (symbol, symbol, limit),
            ).fetchall()
            irows = db.execute(
                """SELECT symbol,income_type,transaction_id,time_ms,asset,amount,trade_id
                   FROM income
                   WHERE (? IS NULL OR symbol=?)
                   ORDER BY time_ms DESC LIMIT ?""",
                (symbol, symbol, limit),
            ).fetchall()

        pnl_by_asset: dict[str, Decimal] = defaultdict(Decimal)
        fees_by_asset: dict[str, Decimal] = defaultdict(Decimal)
        funding_by_asset: dict[str, Decimal] = defaultdict(Decimal)
        trades_out: list[dict[str, Any]] = []
        for t in trows:
            pnl_by_asset[t["margin_asset"]] += Decimal(t["realized_pnl"])
            fees_by_asset[t["commission_asset"]] += Decimal(t["commission"])
            trades_out.append(
                {
                    "symbol": t["symbol"],
                    "trade_id": t["trade_id"],
                    "order_id": t["order_id"],
                    "time_ms": t["time_ms"],
                    "side": t["side"],
                    "price": amount(t["price"]),
                    "quantity": amount(t["quantity"]),
                    "realized_pnl": amount(t["realized_pnl"]),
                    "margin_asset": t["margin_asset"],
                    "commission": amount(t["commission"]),
                    "commission_asset": t["commission_asset"],
                }
            )
        for inc in irows:
            if inc["income_type"] == "FUNDING_FEE":
                funding_by_asset[inc["asset"]] += Decimal(inc["amount"])

        return "AVAILABLE", {
            "status": "AVAILABLE",
            "trade_count": len(trades_out),
            "realized_pnl_by_asset": {k: amount(v) for k, v in sorted(pnl_by_asset.items())},
            "fees_by_asset": {k: amount(v) for k, v in sorted(fees_by_asset.items())},
            "funding_by_asset": {k: amount(v) for k, v in sorted(funding_by_asset.items())},
            "trades": trades_out,
        }
    except READ_ERRORS:
        return "UNAVAILABLE", {
            "status": "UNAVAILABLE",
            "trade_count": 0,
            "realized_pnl_by_asset": {},
            "fees_by_asset": {},
            "funding_by_asset": {},
            "trades": [],
        }


def _card_to_episode_map(config) -> dict[str, str]:
    mapping: dict[str, str] = {}
    try:
        with source(config, "decision") as db:
            rows = db.execute(
                "SELECT id, episode_id FROM cards WHERE episode_id IS NOT NULL"
            ).fetchall()
            for r in rows:
                mapping[r["id"]] = r["episode_id"]
    except READ_ERRORS:
        pass
    return mapping
