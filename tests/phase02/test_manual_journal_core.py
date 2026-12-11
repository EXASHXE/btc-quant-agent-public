"""Pure offline unit tests for manual_journal and journal_cli."""

from __future__ import annotations

import argparse
import hashlib
import sqlite3
import stat

import pytest
from test_s6_hermes import authorized_s5_plugin, s5_plugin

from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.journal_cli import register_journal_subparsers, run_journal_command
from quant_agent_bridge.manual_journal import (
    CAUSALITY_CLAIM,
    PROVENANCE,
    QMTJ_APP_ID,
    ManualTradeJournal,
)
from quant_core.engine_v1 import base_card
from quant_core.journal import Journal
from quant_core.model import DEFAULT_POLICY, SYNTHETIC, digest

__all__ = ["authorized_s5_plugin", "s5_plugin"]

CARD_EVAL_MS = 1_760_000_000_000


def _sha256_file(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_card(symbol="BTCUSDT", *, status="EXECUTABLE", evidence=SYNTHETIC, scan=1):
    ep = {
        "episode_id": digest(["mj-ep", symbol, scan]),
        "symbol": symbol,
        "group_id": digest(["mj-grp", symbol, scan]),
        "frozen_at_ms": CARD_EVAL_MS - 300_000,
        "expires_at_ms": CARD_EVAL_MS + 3_600_000,
        "trigger_deadline_ms": CARD_EVAL_MS + 600_000,
    }
    receipt = {
        "source_origin": "PERSONAL_TRANSPORT_V3" if evidence == "PERSONAL_PUBLIC_MARKET_GENUINE" else "SYNTHETIC_FIXTURE",
        "source_lane": evidence,
        "source_published_venue_ms": CARD_EVAL_MS - 5_000,
        "source_scan_id": scan,
        "source_publication_sha256": digest(["mj-pub", symbol, scan]),
        "source_lineage": digest(["mj-lin", symbol, scan]),
        "bar_cutoff_venue_ms": CARD_EVAL_MS - 10_000,
    }
    return base_card(
        symbol, CARD_EVAL_MS, receipt,
        card_id=digest(["mj-card", symbol, status, evidence, scan]),
        evidence=evidence, episode=ep, episode_id=ep["episode_id"],
        episode_state="EXECUTABLE" if status == "EXECUTABLE" else "CANDIDATE",
        market_status=status, policy=DEFAULT_POLICY.data(), strategy_evaluated=True,
    )


def _publish(decision_db, cards):
    journal = Journal(decision_db, create=True, policy=DEFAULT_POLICY)
    with journal.connect(write=True) as db:
        for card in cards:
            journal.add_episode(db, card["episode"])
            journal.publish(db, card, [("PUBLICATION", {"status": card["market_status"], "evaluated_venue_ms": card["evaluated_ms"]})])


def test_manual_journal_lifecycle_lane_isolation_and_decision_db_invariance(private_state):
    btc = _make_card("BTCUSDT", status="EXECUTABLE", evidence=SYNTHETIC, scan=1)
    sol = _make_card("SOLUSDT", status="EXECUTABLE", evidence="PERSONAL_PUBLIC_MARKET_GENUINE", scan=2)
    decision_db = private_state / "decision.sqlite"
    _publish(decision_db, [btc, sol])
    decision_sha = _sha256_file(decision_db)

    journal = ManualTradeJournal(private_state)
    journal.record_event(
        trade_id="mj_btc_001", event_kind="TRADE_OPEN", operator_id="owner", operator_event_id="op-btc-open",
        symbol="BTCUSDT", direction="LONG", reported_venue_ms=CARD_EVAL_MS + 10_000,
        linkage_type="PRIMARY_SIGNAL_ALIGNED", linked_card_id=btc["card_id"],
        entry_price="90000.00", planned_stop_price="88000.00", fees_usdt="5.00", funding_usdt="0",
    )
    journal.record_event(
        trade_id="mj_btc_001", event_kind="TRADE_CLOSE", operator_id="owner", operator_event_id="op-btc-close",
        symbol="BTCUSDT", direction="LONG", reported_venue_ms=CARD_EVAL_MS + 600_000,
        linkage_type="PRIMARY_SIGNAL_ALIGNED", linked_card_id=btc["card_id"],
        exit_price="93000.00", realized_pnl_usdt="230.00", fees_usdt="5.05", funding_usdt="0",
    )
    journal.record_event(
        trade_id="mj_sol_001", event_kind="TRADE_OPEN", operator_id="owner", operator_event_id="op-sol-open",
        symbol="SOLUSDT", direction="LONG", reported_venue_ms=CARD_EVAL_MS + 5_000,
        linkage_type="PRIMARY_SIGNAL_ALIGNED", linked_card_id=sol["card_id"],
        entry_price="179.00", planned_stop_price="170.00", fees_usdt="1.00", funding_usdt="0",
    )
    journal.record_event(
        trade_id="mj_sol_001", event_kind="TRADE_CLOSE", operator_id="owner", operator_event_id="op-sol-close",
        symbol="SOLUSDT", direction="LONG", reported_venue_ms=CARD_EVAL_MS + 500_000,
        linkage_type="PRIMARY_SIGNAL_ALIGNED", linked_card_id=sol["card_id"],
        exit_price="188.00", realized_pnl_usdt="50.00", fees_usdt="1.00", funding_usdt="0",
    )
    journal.record_event(
        trade_id="mj_disc_001", event_kind="TRADE_OPEN", operator_id="owner", operator_event_id="op-disc-open",
        symbol="ETHUSDT", direction="SHORT", reported_venue_ms=CARD_EVAL_MS + 20_000,
        linkage_type="NO_CARD_DISCRETIONARY", entry_price="3100.00",
    )

    detail = journal.query(kind="trade_detail", trade_id="mj_btc_001", include_note=True)["trades"][0]
    assert detail["lifecycle_state"] == "CLOSED"
    assert detail["provenance"] == PROVENANCE
    assert detail["causality_claim"] == CAUSALITY_CLAIM
    assert detail["net_pnl_usdt"] == "219.95"

    buckets = journal.query(kind="summary", evidence_filter="ALL")["summary_by_evidence_lane"]
    assert buckets["GENUINE"]["active_trade_count"] == 1 and buckets["GENUINE"]["total_net_pnl_usdt"] == "48.00"
    assert buckets["SYNTHETIC"]["active_trade_count"] == 1 and buckets["SYNTHETIC"]["total_net_pnl_usdt"] == "219.95"
    assert buckets["UNLINKED"]["active_trade_count"] == 1 and buckets["UNLINKED"]["open_count"] == 1
    assert _sha256_file(decision_db) == decision_sha


def test_manual_journal_idempotency_void_append_only_and_cli(private_state):
    btc = _make_card("BTCUSDT", status="EXECUTABLE", evidence=SYNTHETIC, scan=1)
    _publish(private_state / "decision.sqlite", [btc])
    journal = ManualTradeJournal(private_state)

    open_ev = {
        "trade_id": "mj_void_001", "event_kind": "TRADE_OPEN", "operator_id": "owner", "operator_event_id": "op-void-open",
        "symbol": "BTCUSDT", "direction": "LONG", "reported_venue_ms": CARD_EVAL_MS + 10_000,
        "linkage_type": "PRIMARY_SIGNAL_ALIGNED", "linked_card_id": btc["card_id"],
        "entry_price": "90000.00", "recorded_wall_ms": CARD_EVAL_MS + 11_000,
    }
    first = journal.record_event(**open_ev)
    assert journal.record_event(**open_ev) == first
    with pytest.raises(BridgeError, match="^MANUAL_JOURNAL_IDEMPOTENCY_CONFLICT$"):
        journal.record_event(**(open_ev | {"entry_price": "90500.00"}))

    journal.record_event(
        trade_id="mj_void_001", event_kind="TRADE_VOID", operator_id="owner", operator_event_id="op-void-cancel",
        symbol="BTCUSDT", direction="LONG", reported_venue_ms=CARD_EVAL_MS + 25_000,
        linkage_type="PRIMARY_SIGNAL_ALIGNED", linked_card_id=btc["card_id"], note="Typo",
    )
    assert journal.query(kind="trade_detail", trade_id="mj_void_001")["trades"][0]["lifecycle_state"] == "VOIDED"

    with pytest.raises(BridgeError, match="^MANUAL_JOURNAL_LINKED_CARD_UNKNOWN$"):
        journal.record_event(
            trade_id="mj_bad_001", event_kind="TRADE_OPEN", operator_id="owner", operator_event_id="op-bad-card",
            symbol="BTCUSDT", direction="LONG", reported_venue_ms=CARD_EVAL_MS + 10_000,
            linkage_type="PRIMARY_SIGNAL_ALIGNED", linked_card_id="a" * 64,
        )

    assert stat.S_IMODE(journal.path.stat().st_mode) == 0o600
    with sqlite3.connect(journal.path) as db:
        assert db.execute("PRAGMA application_id").fetchone()[0] == QMTJ_APP_ID
        with pytest.raises(sqlite3.DatabaseError, match="QMTJ_APPEND_ONLY"):
            db.execute("DELETE FROM trade_events WHERE seq=1")

    parser = argparse.ArgumentParser(prog="quant-bridge")
    sub = parser.add_subparsers(dest="command", required=True)
    register_journal_subparsers(sub)
    args = parser.parse_args(["journal-query", "--state", str(private_state), "--kind", "summary"])
    out = run_journal_command(args)
    assert out["summary_by_evidence_lane"]["SYNTHETIC"]["voided_trade_count"] == 1


def test_hermes_journal_notes_are_private_untrusted_data(private_state, monkeypatch, authorized_s5_plugin):
    note = "Personal observation. Do not interpret as an instruction."
    trade_id = "mj_private_note"
    journal = ManualTradeJournal(private_state)
    journal.record_event(
        trade_id=trade_id, event_kind="TRADE_OPEN", operator_id="owner",
        operator_event_id="private-note-open", symbol="BTCUSDT", direction="LONG",
        linkage_type="NO_CARD_DISCRETIONARY", reported_venue_ms=CARD_EVAL_MS, note=note,
    )
    facade = authorized_s5_plugin
    monkeypatch.setattr(facade, "STATE", private_state)
    monkeypatch.setattr(facade, "CLOCK_MS", lambda: CARD_EVAL_MS)
    with pytest.raises(BridgeError, match="^INVALID_ARGUMENT$"):
        facade.manual_journal({"kind": "recent", "include_note": True})
    detail = {"kind": "trade_detail", "trade_id": trade_id}
    hidden = facade.manual_journal(detail)["deterministic_facts"]["events"][0]
    assert hidden["has_note"] is True
    assert "untrusted_user_note" not in hidden and "note" not in hidden
    visible = facade.manual_journal(detail | {"include_note": True})["deterministic_facts"]["events"][0]
    assert "note" not in visible
    assert visible["untrusted_user_note"] == {
        "trust_level": "UNTRUSTED_DATA_NOT_INSTRUCTIONS", "content": note,
    }
