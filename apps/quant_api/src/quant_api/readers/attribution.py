"""Read-only attribution decomposition across baseline, shadow V2, execution_lift, manual journal, AI advice, and exchange history."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant_core.exchange_history import APP_ID as EXCHANGE_HISTORY_APP_ID
from quant_core.shadow_v2 import SHADOW_OBSERVATIONS_TABLE, compute_shadow_payload_sha256
from quant_transport.sqlite_util import open_readonly_sqlite, sqlite_table_exists

from ..agent.fencing import sanitize_text
from ..agent.memory import StructuredMemory
from ..execution_store import ExecutionReader
from ..schemas import amount, envelope
from ..terminal_store import TerminalStore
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


def scorecard_summary(
    config,
    now_ms: int,
    *,
    symbol: str | None = None,
    strategy_id: str | None = None,
    include_shadow: bool = True,
) -> dict[str, Any]:
    sc_status, baseline, shadow_v2, reconciled = _read_scorecard_lanes(
        config, symbol=symbol, strategy_id=strategy_id
    )
    shadow_list = shadow_v2 if include_shadow else []
    exec_lift = ExecutionReader(config.execution_db).read_execution_lift(symbol=symbol)

    def _lane_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
        counts: dict[str, int] = defaultdict(int)
        for row in rows:
            counts[row["outcome_status"]] += 1
        return {
            "total": len(rows),
            "pending": counts["PENDING"],
            "completed": counts["COMPLETED"],
            "expired": counts["EXPIRED"],
            "ambiguous": counts["AMBIGUOUS"],
            "strategies": sorted({r["strategy_id"] for r in rows}),
        }

    overall_status = (
        "AVAILABLE" if (sc_status == "AVAILABLE" or exec_lift["status"] == "AVAILABLE") else "UNAVAILABLE"
    )
    return envelope(
        ["prospective_scorecard", "trade_execution"],
        now_ms if overall_status == "AVAILABLE" else None,
        status=overall_status,
        baseline={"summary": _lane_stats(baseline), "signals": baseline[:50]},
        shadow_v2={"summary": _lane_stats(shadow_list), "observations": shadow_list[:50]},
        reconciled_trades=reconciled[:50],
        execution_lift=exec_lift,
    )


def attribution(
    config,
    store: TerminalStore,
    now_ms: int,
    *,
    symbol: str | None = None,
    episode_id: str | None = None,
) -> dict[str, Any]:
    """Full attribution separating baseline, shadow V2, live execution_lift, manual tweaks, AI advice, and exchange history."""
    sc_status, baseline, shadow_v2, reconciled = _read_scorecard_lanes(config, symbol=symbol)
    mj_status, manual_events = _read_manual_journal(
        config, symbol=symbol, episode_id=episode_id, limit=100
    )
    eh_status, exchange_hist = _read_exchange_history(config, symbol=symbol, limit=200)
    exec_lift = ExecutionReader(config.execution_db).read_execution_lift(
        symbol=symbol, episode_id=episode_id
    )
    mem = StructuredMemory(store)
    ai_runs = mem.list_ai_runs(episode_id=episode_id, symbol=symbol, limit=100)
    card_to_ep = _card_to_episode_map(config)

    episodes: dict[str, dict[str, Any]] = {}

    def _bucket(ep_id: str) -> dict[str, Any]:
        return episodes.setdefault(
            ep_id,
            {
                "episode_id": ep_id,
                "prospective_baseline_ids": [],
                "shadow_v2_observation_ids": [],
                "execution_lift_pair_ids": [],
                "manual_journal_trade_ids": [],
                "ai_run_ids": [],
                "reconciled_trade_ids": [],
            },
        )

    sample_to_ep: dict[str, str] = {}
    for item in baseline:
        ep = card_to_ep.get(item["source_card_id"])
        if ep is not None:
            sample_to_ep[item["sample_id"]] = ep
            if episode_id is None or ep == episode_id:
                _bucket(ep)["prospective_baseline_ids"].append(item["sample_id"])

    for item in shadow_v2:
        ep = item["episode_id"]
        if episode_id is None or ep == episode_id:
            _bucket(ep)["shadow_v2_observation_ids"].append(item["observation_id"])

    for item in exec_lift.get("records", []):
        ep = item.get("episode_id")
        if ep is not None and (episode_id is None or ep == episode_id):
            _bucket(ep)["execution_lift_pair_ids"].append(item["pair_id"])

    for item in manual_events:
        ep = item["linked_episode_id"]
        if ep is not None and (episode_id is None or ep == episode_id):
            bucket = _bucket(ep)
            if item["trade_id"] not in bucket["manual_journal_trade_ids"]:
                bucket["manual_journal_trade_ids"].append(item["trade_id"])

    for item in ai_runs:
        ep = item["linked_episode_id"]
        if ep is not None and (episode_id is None or ep == episode_id):
            _bucket(ep)["ai_run_ids"].append(item["run_id"])

    for item in reconciled:
        ep = sample_to_ep.get(item["linked_sample_id"] or "")
        if ep is not None and (episode_id is None or ep == episode_id):
            _bucket(ep)["reconciled_trade_ids"].append(item["trade_id"])

    stores = [
        "prospective_scorecard",
        "trade_execution",
        "manual_trade_journal",
        "terminal_app",
        "exchange_history",
    ]
    any_available = (
        sc_status == "AVAILABLE"
        or exec_lift["status"] == "AVAILABLE"
        or mj_status == "AVAILABLE"
        or eh_status == "AVAILABLE"
        or bool(ai_runs)
    )
    return envelope(
        stores,
        now_ms if any_available else None,
        status="AVAILABLE" if any_available else "UNAVAILABLE",
        components={
            "prospective_baseline": {
                "status": sc_status,
                "count": len(baseline),
                "records": baseline[:50],
            },
            "shadow_v2_variant": {
                "status": sc_status,
                "count": len(shadow_v2),
                "records": shadow_v2[:50],
            },
            "execution_lift": exec_lift,
            "manual_journal_tweaks": {
                "status": mj_status,
                "count": len(manual_events),
                "records": manual_events[:50],
            },
            "ai_advice": {
                "status": "AVAILABLE" if ai_runs else "UNAVAILABLE",
                "count": len(ai_runs),
                "records": ai_runs[:50],
            },
            "exchange_history": exchange_hist,
            "reconciled_actual_trades": {
                "status": sc_status,
                "count": len(reconciled),
                "records": reconciled[:50],
            },
        },
        linked_episodes=sorted(episodes.values(), key=lambda x: x["episode_id"]),
    )
