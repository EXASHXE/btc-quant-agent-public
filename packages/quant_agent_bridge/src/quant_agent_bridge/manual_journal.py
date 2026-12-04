"""Physically separate append-only QMTJ SQLite manual trade journal."""

from __future__ import annotations

import re
import sqlite3
import time
from collections import defaultdict
from contextlib import contextmanager
from copy import deepcopy
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from quant_core.model import DecisionError, digest, encode
from quant_core.reader import CoreJournalReader
from quant_transport.budget import secure_database
from quant_transport.routes import SourceBlocked

from .account_model import (
    ANY_SYMBOL_RE,
    DIRECTIONS,
    MARGIN_TYPES,
    MARKET_STATUSES,
    POSITION_MODES,
    SHA256_RE,
    dec_str,
    parse_decimal_str,
    require_positive_epoch_ms,
)
from .account_store import _open_verified_0600_file, _strict_json_loads
from .facade import BridgeError, card_evidence

QMTJ_APP_ID = 0x514D544A
QMTJ_USER_VERSION = 1
JOURNAL_DB_NAME = "manual_trade_journal.sqlite"
JOURNAL_SCHEMA_ID = "S8_MANUAL_TRADE_JOURNAL_V1"
ENTRY_SCHEMA = "S8_MANUAL_TRADE_JOURNAL_ENTRY_V1"
PROJECTION_SCHEMA = "S8_MANUAL_TRADE_JOURNAL_PROJECTION_V1"

PROVENANCE = "OWNER_MANUAL_REPORTED"
CAUSALITY_CLAIM = "NON_CAUSAL_MANUAL_ATTRIBUTION_ONLY"

TRADE_ID_RE = re.compile(r"^[a-z0-9_-]{8,64}$")
TAG_RE = re.compile(r"^[A-Za-z0-9_:-]{1,40}$")

EVENT_KINDS = frozenset(
    {
        "TRADE_OPEN",
        "TRADE_ADD",
        "TRADE_PARTIAL_CLOSE",
        "TRADE_CLOSE",
        "TRADE_NOTE",
        "TRADE_AMEND",
        "TRADE_VOID",
    }
)
LINKAGE_TYPES = frozenset(
    {
        "PRIMARY_SIGNAL_ALIGNED",
        "CONTEXT_ONLY",
        "COUNTER_SIGNAL",
        "NO_CARD_DISCRETIONARY",
        "POST_HOC_TAGGED",
    }
)
RULE_ADHERENCE_TAGS = frozenset(
    {
        "FOLLOWED_PLAN_AS_REPORTED",
        "DEVIATED_ENTRY",
        "DEVIATED_STOP",
        "DEVIATED_EXIT",
        "DISCRETIONARY_OVERRIDE",
        "UNKNOWN",
    }
)
RECONCILIATION_STATUSES = frozenset(
    {
        "UNRECONCILED_MANUAL_ONLY",
        "MATCHED_SYNTHETIC_SNAPSHOT",
        "MATCHED_LAYER2_SNAPSHOT",
        "DISCREPANCY_FLAGGED",
    }
)
EXCHANGE_FILL_VERIFICATIONS = frozenset(
    {
        "UNKNOWN",
        "SYNTHETIC_SNAPSHOT_ONLY",
        "LAYER2_SNAPSHOT_MATCHED",
        "DISCREPANCY_FLAGGED",
    }
)
EVIDENCE_LANES = frozenset({"GENUINE", "SYNTHETIC", "UNLINKED"})

_ENTRY_KEYS = frozenset(
    {
        "schema",
        "trade_id",
        "event_kind",
        "operator_id",
        "operator_event_id",
        "provenance",
        "causality_claim",
        "reconciliation_status",
        "exchange_fill_verification",
        "symbol",
        "direction",
        "position_mode",
        "margin_type",
        "linked_card_id",
        "linked_episode_id",
        "linked_card_evidence",
        "linked_card_market_status_at_link",
        "linkage_type",
        "rule_adherence_tag",
        "reported_venue_ms",
        "recorded_wall_ms",
        "entry_price",
        "exit_price",
        "quantity_base",
        "notional_usdt",
        "planned_stop_price",
        "planned_tp_price",
        "realized_pnl_usdt",
        "fees_usdt",
        "funding_usdt",
        "note",
        "tags",
    }
)

META_TABLE_DDL = (
    "CREATE TABLE journal_meta (\n"
    "    schema_id TEXT NOT NULL CHECK(schema_id = 'S8_MANUAL_TRADE_JOURNAL_V1'),\n"
    "    created_wall_ms INTEGER NOT NULL CHECK(created_wall_ms > 0)\n"
    ")"
)
EVENTS_TABLE_DDL = (
    "CREATE TABLE trade_events (\n"
    "    seq INTEGER PRIMARY KEY,\n"
    "    event_id TEXT NOT NULL UNIQUE,\n"
    "    trade_id TEXT NOT NULL,\n"
    "    event_kind TEXT NOT NULL CHECK(event_kind IN (\n"
    "        'TRADE_OPEN','TRADE_ADD','TRADE_PARTIAL_CLOSE',\n"
    "        'TRADE_CLOSE','TRADE_NOTE','TRADE_AMEND','TRADE_VOID'\n"
    "    )),\n"
    "    symbol TEXT NOT NULL,\n"
    "    linked_card_id TEXT,\n"
    "    linked_episode_id TEXT,\n"
    "    linked_card_evidence TEXT NOT NULL CHECK(linked_card_evidence IN ('GENUINE','SYNTHETIC','UNLINKED')),\n"
    "    linkage_type TEXT NOT NULL CHECK(linkage_type IN (\n"
    "        'PRIMARY_SIGNAL_ALIGNED','CONTEXT_ONLY','COUNTER_SIGNAL',\n"
    "        'NO_CARD_DISCRETIONARY','POST_HOC_TAGGED'\n"
    "    )),\n"
    "    reported_venue_ms INTEGER NOT NULL CHECK(reported_venue_ms > 0),\n"
    "    recorded_wall_ms INTEGER NOT NULL CHECK(recorded_wall_ms > 0),\n"
    "    payload TEXT NOT NULL,\n"
    "    payload_sha TEXT NOT NULL,\n"
    "    prior_sha TEXT,\n"
    "    chain_sha TEXT NOT NULL,\n"
    "    CHECK(\n"
    "        (linked_card_id IS NULL AND linked_card_evidence = 'UNLINKED' AND linkage_type = 'NO_CARD_DISCRETIONARY')\n"
    "        OR (linked_card_id IS NOT NULL AND linked_card_evidence IN ('GENUINE','SYNTHETIC') AND linkage_type != 'NO_CARD_DISCRETIONARY')\n"
    "    )\n"
    ")"
)
INDEX_TRADE_DDL = "CREATE INDEX idx_trade_events_trade ON trade_events(trade_id, seq)"
INDEX_CARD_DDL = "CREATE INDEX idx_trade_events_card ON trade_events(linked_card_id, seq)"
INDEX_SYMBOL_DDL = (
    "CREATE INDEX idx_trade_events_symbol_time ON trade_events(symbol, reported_venue_ms DESC, seq DESC)"
)
META_UPDATE_TRIGGER = (
    "CREATE TRIGGER lock_journal_meta_UPDATE BEFORE UPDATE ON journal_meta\n"
    "BEGIN SELECT RAISE(ABORT, 'QMTJ_APPEND_ONLY'); END"
)
META_DELETE_TRIGGER = (
    "CREATE TRIGGER lock_journal_meta_DELETE BEFORE DELETE ON journal_meta\n"
    "BEGIN SELECT RAISE(ABORT, 'QMTJ_APPEND_ONLY'); END"
)
EVENTS_UPDATE_TRIGGER = (
    "CREATE TRIGGER lock_trade_events_UPDATE BEFORE UPDATE ON trade_events\n"
    "BEGIN SELECT RAISE(ABORT, 'QMTJ_APPEND_ONLY'); END"
)
EVENTS_DELETE_TRIGGER = (
    "CREATE TRIGGER lock_trade_events_DELETE BEFORE DELETE ON trade_events\n"
    "BEGIN SELECT RAISE(ABORT, 'QMTJ_APPEND_ONLY'); END"
)
EXPECTED_QMTJ_SCHEMA = {
    "journal_meta": META_TABLE_DDL,
    "trade_events": EVENTS_TABLE_DDL,
    "idx_trade_events_trade": INDEX_TRADE_DDL,
    "idx_trade_events_card": INDEX_CARD_DDL,
    "idx_trade_events_symbol_time": INDEX_SYMBOL_DDL,
    "lock_journal_meta_UPDATE": META_UPDATE_TRIGGER,
    "lock_journal_meta_DELETE": META_DELETE_TRIGGER,
    "lock_trade_events_UPDATE": EVENTS_UPDATE_TRIGGER,
    "lock_trade_events_DELETE": EVENTS_DELETE_TRIGGER,
}

_QUANT_4DP = Decimal("0.0001")


def _require_mj(ok: object) -> None:
    if not ok:
        raise BridgeError("MANUAL_JOURNAL_INVALID")


def _canonical_idempotency_subset(entry: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in entry.items() if k != "recorded_wall_ms"}


def validate_journal_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Validate ManualTradeJournalEntryV1 strictly against schema & invariants."""
    if type(entry) is not dict or set(entry) != _ENTRY_KEYS:
        raise BridgeError("MANUAL_JOURNAL_INVALID")
    _require_mj(entry["schema"] == ENTRY_SCHEMA)
    _require_mj(type(entry["trade_id"]) is str and TRADE_ID_RE.fullmatch(entry["trade_id"]))
    _require_mj(type(entry["event_kind"]) is str and entry["event_kind"] in EVENT_KINDS)
    _require_mj(type(entry["operator_id"]) is str and 1 <= len(entry["operator_id"]) <= 120)
    _require_mj(
        type(entry["operator_event_id"]) is str and 1 <= len(entry["operator_event_id"]) <= 120
    )
    _require_mj(entry["provenance"] == PROVENANCE)
    _require_mj(entry["causality_claim"] == CAUSALITY_CLAIM)
    _require_mj(
        type(entry["reconciliation_status"]) is str
        and entry["reconciliation_status"] in RECONCILIATION_STATUSES
    )
    _require_mj(
        type(entry["exchange_fill_verification"]) is str
        and entry["exchange_fill_verification"] in EXCHANGE_FILL_VERIFICATIONS
    )
    _require_mj(type(entry["symbol"]) is str and ANY_SYMBOL_RE.fullmatch(entry["symbol"]))
    _require_mj(type(entry["direction"]) is str and entry["direction"] in DIRECTIONS)
    _require_mj(type(entry["position_mode"]) is str and entry["position_mode"] in POSITION_MODES)
    _require_mj(type(entry["margin_type"]) is str and entry["margin_type"] in MARGIN_TYPES)

    linked_card_id = entry["linked_card_id"]
    linked_ep = entry["linked_episode_id"]
    linked_ev = entry["linked_card_evidence"]
    linked_ms_status = entry["linked_card_market_status_at_link"]
    linkage_type = entry["linkage_type"]

    _require_mj(type(linked_ev) is str and linked_ev in EVIDENCE_LANES)
    _require_mj(type(linkage_type) is str and linkage_type in LINKAGE_TYPES)
    _require_mj(
        linked_ep is None or (type(linked_ep) is str and len(linked_ep) <= 128)
    )
    _require_mj(
        linked_ms_status is None
        or (type(linked_ms_status) is str and linked_ms_status in MARKET_STATUSES)
    )
    if linked_card_id is None:
        _require_mj(linked_ev == "UNLINKED" and linkage_type == "NO_CARD_DISCRETIONARY")
    else:
        _require_mj(type(linked_card_id) is str and SHA256_RE.fullmatch(linked_card_id))
        _require_mj(linked_ev in {"GENUINE", "SYNTHETIC"} and linkage_type != "NO_CARD_DISCRETIONARY")

    _require_mj(
        type(entry["rule_adherence_tag"]) is str
        and entry["rule_adherence_tag"] in RULE_ADHERENCE_TAGS
    )
    require_positive_epoch_ms(
        entry["reported_venue_ms"], nullable=False, error_code="MANUAL_JOURNAL_INVALID"
    )
    require_positive_epoch_ms(
        entry["recorded_wall_ms"], nullable=False, error_code="MANUAL_JOURNAL_INVALID"
    )

    for price_field in ("entry_price", "exit_price", "quantity_base", "notional_usdt", "planned_stop_price", "planned_tp_price"):
        parse_decimal_str(
            entry[price_field],
            nullable=True,
            positive=True,
            error_code="MANUAL_JOURNAL_INVALID",
        )
    parse_decimal_str(
        entry["realized_pnl_usdt"], nullable=True, error_code="MANUAL_JOURNAL_INVALID"
    )
    parse_decimal_str(
        entry["fees_usdt"], nullable=True, nonnegative=True, error_code="MANUAL_JOURNAL_INVALID"
    )
    parse_decimal_str(
        entry["funding_usdt"], nullable=True, error_code="MANUAL_JOURNAL_INVALID"
    )

    note = entry["note"]
    _require_mj(type(note) is str and len(note) <= 2000)
    tags = entry["tags"]
    _require_mj(type(tags) is list and len(tags) <= 16)
    for tag in tags:
        _require_mj(type(tag) is str and TAG_RE.fullmatch(tag))

    return deepcopy(entry)


class ManualTradeJournal:
    """Append-only hash-chained QMTJ journal completely separate from decision.sqlite."""

    def __init__(
        self,
        state_or_path: Path | str,
        *,
        decision_db_path: Path | str | None = None,
    ) -> None:
        target = Path(state_or_path).absolute()
        if target.suffix == ".sqlite":
            self.path = target
            state_dir = target.parent
        else:
            self.path = target / JOURNAL_DB_NAME
            state_dir = target
        self.decision_path = (
            Path(decision_db_path).absolute()
            if decision_db_path is not None
            else state_dir / "decision.sqlite"
        )
        if self.path == self.decision_path or self.path.name in {
            "decision.sqlite",
            "bridge_outbox.sqlite",
            "account_snapshots.sqlite",
        }:
            raise BridgeError("MANUAL_JOURNAL_INVALID")

    @contextmanager
    def _connect(self, *, write: bool = False):
        mode = "rw" if write else "ro"
        db = sqlite3.connect(self.path.as_uri() + f"?mode={mode}", uri=True, timeout=3)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            if write:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE")
            else:
                db.execute("PRAGMA query_only=ON")
                db.execute("BEGIN")
            yield db
            if write:
                db.commit()
        except BaseException:
            if write:
                db.rollback()
            raise
        finally:
            db.close()

    def _init_db(self) -> None:
        try:
            secure_database(self.path)
        except (SourceBlocked, OSError) as exc:
            raise BridgeError("MANUAL_JOURNAL_INTEGRITY_FAILURE") from exc
        with self._connect(write=True) as db:
            app_id = db.execute("PRAGMA application_id").fetchone()[0]
            if app_id == 0:
                if db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                    raise BridgeError("MANUAL_JOURNAL_INTEGRITY_FAILURE")
                db.execute(META_TABLE_DDL)
                db.execute(EVENTS_TABLE_DDL)
                db.execute(INDEX_TRADE_DDL)
                db.execute(INDEX_CARD_DDL)
                db.execute(INDEX_SYMBOL_DDL)
                db.execute(META_UPDATE_TRIGGER)
                db.execute(META_DELETE_TRIGGER)
                db.execute(EVENTS_UPDATE_TRIGGER)
                db.execute(EVENTS_DELETE_TRIGGER)
                db.execute(f"PRAGMA application_id={QMTJ_APP_ID}")
                db.execute(f"PRAGMA user_version={QMTJ_USER_VERSION}")
                now_ms = max(1, time.time_ns() // 1_000_000)
                db.execute(
                    "INSERT INTO journal_meta(schema_id, created_wall_ms) VALUES (?,?)",
                    (JOURNAL_SCHEMA_ID, now_ms),
                )
            else:
                self._verify_schema(db)

    @staticmethod
    def _verify_schema(db: sqlite3.Connection) -> None:
        app_id = db.execute("PRAGMA application_id").fetchone()[0]
        user_ver = db.execute("PRAGMA user_version").fetchone()[0]
        if app_id != QMTJ_APP_ID or user_ver != QMTJ_USER_VERSION:
            raise BridgeError("MANUAL_JOURNAL_INTEGRITY_FAILURE")
        rows = {
            row["name"]: row["sql"]
            for row in db.execute(
                "SELECT name, sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"
            )
        }
        if set(rows) != set(EXPECTED_QMTJ_SCHEMA):
            raise BridgeError("MANUAL_JOURNAL_INTEGRITY_FAILURE")
        for name, expected_sql in EXPECTED_QMTJ_SCHEMA.items():
            if rows[name] != expected_sql:
                raise BridgeError("MANUAL_JOURNAL_INTEGRITY_FAILURE")
        meta = db.execute("SELECT schema_id, created_wall_ms FROM journal_meta").fetchall()
        if len(meta) != 1 or meta[0]["schema_id"] != JOURNAL_SCHEMA_ID or meta[0]["created_wall_ms"] <= 0:
            raise BridgeError("MANUAL_JOURNAL_INTEGRITY_FAILURE")

    @staticmethod
    def _chain_digest(
        *,
        seq: int,
        event_id: str,
        trade_id: str,
        event_kind: str,
        symbol: str,
        linked_card_id: str | None,
        linked_episode_id: str | None,
        linked_card_evidence: str,
        linkage_type: str,
        reported_venue_ms: int,
        recorded_wall_ms: int,
        payload_sha: str,
        prior_sha: str | None,
    ) -> str:
        return digest(
            {
                "seq": seq,
                "event_id": event_id,
                "trade_id": trade_id,
                "event_kind": event_kind,
                "symbol": symbol,
                "linked_card_id": linked_card_id,
                "linked_episode_id": linked_episode_id,
                "linked_card_evidence": linked_card_evidence,
                "linkage_type": linkage_type,
                "reported_venue_ms": reported_venue_ms,
                "recorded_wall_ms": recorded_wall_ms,
                "payload_sha": payload_sha,
                "prior_sha": prior_sha,
            }
        )

    def _verify_all_rows(self, db: sqlite3.Connection) -> list[tuple[sqlite3.Row, dict[str, Any]]]:
        expected_seq = 1
        prev_chain: str | None = None
        verified: list[tuple[sqlite3.Row, dict[str, Any]]] = []
        for row in db.execute("SELECT * FROM trade_events ORDER BY seq ASC"):
            if row["seq"] != expected_seq or row["prior_sha"] != prev_chain:
                raise BridgeError("MANUAL_JOURNAL_INTEGRITY_FAILURE")
            try:
                payload = _strict_json_loads(row["payload"])
            except ValueError as exc:
                raise BridgeError("MANUAL_JOURNAL_INTEGRITY_FAILURE") from exc
            if type(payload) is not dict:
                raise BridgeError("MANUAL_JOURNAL_INTEGRITY_FAILURE")
            try:
                validate_journal_entry(payload)
            except BridgeError as exc:
                raise BridgeError("MANUAL_JOURNAL_INTEGRITY_FAILURE") from exc

            expected_event_id = digest(["QMTJ_V1", payload["operator_event_id"]])
            payload_sha = digest(payload)
            if (
                row["event_id"] != expected_event_id
                or row["payload_sha"] != payload_sha
                or row["trade_id"] != payload["trade_id"]
                or row["event_kind"] != payload["event_kind"]
                or row["symbol"] != payload["symbol"]
                or row["linked_card_id"] != payload["linked_card_id"]
                or row["linked_episode_id"] != payload["linked_episode_id"]
                or row["linked_card_evidence"] != payload["linked_card_evidence"]
                or row["linkage_type"] != payload["linkage_type"]
                or row["reported_venue_ms"] != payload["reported_venue_ms"]
                or row["recorded_wall_ms"] != payload["recorded_wall_ms"]
            ):
                raise BridgeError("MANUAL_JOURNAL_INTEGRITY_FAILURE")

            expected_chain = self._chain_digest(
                seq=row["seq"],
                event_id=row["event_id"],
                trade_id=row["trade_id"],
                event_kind=row["event_kind"],
                symbol=row["symbol"],
                linked_card_id=row["linked_card_id"],
                linked_episode_id=row["linked_episode_id"],
                linked_card_evidence=row["linked_card_evidence"],
                linkage_type=row["linkage_type"],
                reported_venue_ms=row["reported_venue_ms"],
                recorded_wall_ms=row["recorded_wall_ms"],
                payload_sha=row["payload_sha"],
                prior_sha=row["prior_sha"],
            )
            if row["chain_sha"] != expected_chain:
                raise BridgeError("MANUAL_JOURNAL_INTEGRITY_FAILURE")

            verified.append((row, payload))
            prev_chain = row["chain_sha"]
            expected_seq += 1
        return verified

    def _read_verified_rows(self) -> list[tuple[sqlite3.Row, dict[str, Any]]]:
        _open_verified_0600_file(
            self.path,
            perm_error="MANUAL_JOURNAL_INTEGRITY_FAILURE",
            missing_error="MANUAL_JOURNAL_UNAVAILABLE",
        )
        try:
            with self._connect(write=False) as db:
                self._verify_schema(db)
                return self._verify_all_rows(db)
        except BridgeError:
            raise
        except (sqlite3.Error, ValueError, TypeError, KeyError, OSError) as exc:
            raise BridgeError("MANUAL_JOURNAL_INTEGRITY_FAILURE") from exc

    def _resolve_card_linkage(
        self,
        *,
        linked_card_id: str | None,
        symbol: str,
        event_kind: str,
        linkage_type: str,
        reported_venue_ms: int,
    ) -> tuple[str | None, str, str | None]:
        if linked_card_id is None:
            _require_mj(linkage_type == "NO_CARD_DISCRETIONARY")
            return None, "UNLINKED", None

        _require_mj(type(linked_card_id) is str and SHA256_RE.fullmatch(linked_card_id))
        _require_mj(linkage_type in LINKAGE_TYPES and linkage_type != "NO_CARD_DISCRETIONARY")

        if not self.decision_path.exists():
            raise BridgeError("MANUAL_JOURNAL_LINKED_CARD_UNKNOWN")
        try:
            card = CoreJournalReader(self.decision_path).card(linked_card_id)
        except DecisionError as exc:
            raise BridgeError("MANUAL_JOURNAL_INTEGRITY_FAILURE") from exc
        if card is None:
            raise BridgeError("MANUAL_JOURNAL_LINKED_CARD_UNKNOWN")

        evidence = card_evidence(card)
        _require_mj(card.get("symbol") == symbol)
        if event_kind == "TRADE_OPEN" and linkage_type != "POST_HOC_TAGGED":
            _require_mj(reported_venue_ms >= card["evaluated_ms"])

        return card.get("episode_id"), evidence, card.get("market_status")

    def record_event(
        self,
        *,
        trade_id: str,
        event_kind: str,
        operator_id: str,
        operator_event_id: str,
        symbol: str,
        direction: str,
        reported_venue_ms: int,
        linkage_type: str,
        position_mode: str = "UNKNOWN",
        margin_type: str = "UNKNOWN",
        linked_card_id: str | None = None,
        rule_adherence_tag: str = "UNKNOWN",
        reconciliation_status: str = "UNRECONCILED_MANUAL_ONLY",
        exchange_fill_verification: str = "UNKNOWN",
        entry_price: str | None = None,
        exit_price: str | None = None,
        quantity_base: str | None = None,
        notional_usdt: str | None = None,
        planned_stop_price: str | None = None,
        planned_tp_price: str | None = None,
        realized_pnl_usdt: str | None = None,
        fees_usdt: str | None = None,
        funding_usdt: str | None = None,
        note: str = "",
        tags: list[str] | tuple[str, ...] = (),
        recorded_wall_ms: int | None = None,
        provenance: str = PROVENANCE,
        causality_claim: str = CAUSALITY_CLAIM,
        human_lifecycle: bool = False,
        enforce_position_quantity: bool = False,
    ) -> dict[str, Any]:
        """Validate, cross-check against decision.sqlite read-only, and append one event."""
        _require_mj(type(symbol) is str and ANY_SYMBOL_RE.fullmatch(symbol))
        _require_mj(type(event_kind) is str and event_kind in EVENT_KINDS)
        _require_mj(type(linkage_type) is str and linkage_type in LINKAGE_TYPES)
        require_positive_epoch_ms(
            reported_venue_ms, nullable=False, error_code="MANUAL_JOURNAL_INVALID"
        )
        wall_ms = (time.time_ns() // 1_000_000) if recorded_wall_ms is None else recorded_wall_ms

        linked_episode_id, linked_evidence, linked_status = self._resolve_card_linkage(
            linked_card_id=linked_card_id,
            symbol=symbol,
            event_kind=event_kind,
            linkage_type=linkage_type,
            reported_venue_ms=reported_venue_ms,
        )

        candidate = {
            "schema": ENTRY_SCHEMA,
            "trade_id": trade_id,
            "event_kind": event_kind,
            "operator_id": operator_id,
            "operator_event_id": operator_event_id,
            "provenance": provenance,
            "causality_claim": causality_claim,
            "reconciliation_status": reconciliation_status,
            "exchange_fill_verification": exchange_fill_verification,
            "symbol": symbol,
            "direction": direction,
            "position_mode": position_mode,
            "margin_type": margin_type,
            "linked_card_id": linked_card_id,
            "linked_episode_id": linked_episode_id,
            "linked_card_evidence": linked_evidence,
            "linked_card_market_status_at_link": linked_status,
            "linkage_type": linkage_type,
            "rule_adherence_tag": rule_adherence_tag,
            "reported_venue_ms": reported_venue_ms,
            "recorded_wall_ms": wall_ms,
            "entry_price": entry_price,
            "exit_price": exit_price,
            "quantity_base": quantity_base,
            "notional_usdt": notional_usdt,
            "planned_stop_price": planned_stop_price,
            "planned_tp_price": planned_tp_price,
            "realized_pnl_usdt": realized_pnl_usdt,
            "fees_usdt": fees_usdt,
            "funding_usdt": funding_usdt,
            "note": note,
            "tags": list(tags),
        }
        validated = validate_journal_entry(candidate)
        return self._append_validated_entry(
            validated, human_lifecycle=human_lifecycle, enforce_position_quantity=enforce_position_quantity,
        )

    def record_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        """Validate a raw ManualTradeJournalEntryV1 payload and append after card cross-check."""
        validated = validate_journal_entry(entry)
        linked_episode_id, linked_evidence, linked_status = self._resolve_card_linkage(
            linked_card_id=validated["linked_card_id"],
            symbol=validated["symbol"],
            event_kind=validated["event_kind"],
            linkage_type=validated["linkage_type"],
            reported_venue_ms=validated["reported_venue_ms"],
        )
        _require_mj(validated["linked_episode_id"] == linked_episode_id)
        _require_mj(validated["linked_card_evidence"] == linked_evidence)
        _require_mj(validated["linked_card_market_status_at_link"] == linked_status)
        return self._append_validated_entry(validated)

    def _append_validated_entry(
        self, validated: dict[str, Any], *, human_lifecycle: bool = False,
        enforce_position_quantity: bool = False,
    ) -> dict[str, Any]:
        event_id = digest(["QMTJ_V1", validated["operator_event_id"]])
        self._init_db()

        with self._connect(write=True) as db:
            self._verify_schema(db)
            verified = self._verify_all_rows(db)

            # Check idempotency BEFORE lifecycle transition check so retries of TRADE_OPEN succeed.
            for _, existing in verified:
                if digest(["QMTJ_V1", existing["operator_event_id"]]) == event_id:
                    if _canonical_idempotency_subset(existing) == _canonical_idempotency_subset(
                        validated
                    ):
                        return deepcopy(existing)
                    raise BridgeError("MANUAL_JOURNAL_IDEMPOTENCY_CONFLICT")

            trade_events = [
                payload for _, payload in verified if payload["trade_id"] == validated["trade_id"]
            ]
            if not trade_events:
                _require_mj(validated["event_kind"] == "TRADE_OPEN")
            else:
                _require_mj(validated["event_kind"] != "TRADE_OPEN")
                _require_mj(not any(ev["event_kind"] == "TRADE_VOID" for ev in trade_events))
                _require_mj(trade_events[0]["symbol"] == validated["symbol"])
                _require_mj(trade_events[0]["direction"] == validated["direction"])

                if human_lifecycle:
                    first = trade_events[0]
                    if first["operator_id"] != validated["operator_id"]:
                        raise BridgeError("MANUAL_JOURNAL_PRINCIPAL_MISMATCH")
                    if ((validated["linked_episode_id"] is not None or validated["event_kind"] == "TRADE_AMEND")
                            and first["linked_episode_id"] != validated["linked_episode_id"]):
                        raise BridgeError("MANUAL_JOURNAL_EPISODE_MISMATCH")
                    if validated["reported_venue_ms"] < max(ev["reported_venue_ms"] for ev in trade_events):
                        raise BridgeError("MANUAL_JOURNAL_ACTION_STALE")
                    if (validated["event_kind"] != "TRADE_NOTE"
                            and any(ev["event_kind"] == "TRADE_CLOSE" for ev in trade_events)):
                        raise BridgeError("MANUAL_JOURNAL_ALREADY_CLOSED")

            if enforce_position_quantity:
                entry_kinds = {"TRADE_OPEN", "TRADE_ADD"}
                exit_kinds = {"TRADE_PARTIAL_CLOSE", "TRADE_CLOSE"}
                entries = [ev for ev in trade_events if ev["event_kind"] in entry_kinds]
                exits = [ev for ev in trade_events if ev["event_kind"] in exit_kinds]
                if any(ev["quantity_base"] is None for ev in [*entries, *exits, validated]):
                    raise BridgeError("TRADE_JOURNAL_POSITION_QUANTITY_UNKNOWN")
                entry_qty = sum((Decimal(ev["quantity_base"]) for ev in entries), Decimal(0))
                exit_qty = sum((Decimal(ev["quantity_base"]) for ev in [*exits, validated]), Decimal(0))
                if exit_qty > entry_qty:
                    raise BridgeError("TRADE_JOURNAL_OVER_CLOSE")
                order_tags = {tag for tag in validated["tags"] if tag.startswith("order:")}
                if any(order_tags.intersection(ev["tags"]) for ev in exits):
                    raise BridgeError("TRADE_JOURNAL_EXIT_ALREADY_LINKED")

            next_seq = (verified[-1][0]["seq"] + 1) if verified else 1
            prior_sha = verified[-1][0]["chain_sha"] if verified else None
            canonical_payload = encode(validated)
            payload_sha = digest(validated)
            chain_sha = self._chain_digest(
                seq=next_seq,
                event_id=event_id,
                trade_id=validated["trade_id"],
                event_kind=validated["event_kind"],
                symbol=validated["symbol"],
                linked_card_id=validated["linked_card_id"],
                linked_episode_id=validated["linked_episode_id"],
                linked_card_evidence=validated["linked_card_evidence"],
                linkage_type=validated["linkage_type"],
                reported_venue_ms=validated["reported_venue_ms"],
                recorded_wall_ms=validated["recorded_wall_ms"],
                payload_sha=payload_sha,
                prior_sha=prior_sha,
            )
            db.execute(
                "INSERT INTO trade_events("
                "seq, event_id, trade_id, event_kind, symbol, linked_card_id, linked_episode_id, "
                "linked_card_evidence, linkage_type, reported_venue_ms, recorded_wall_ms, "
                "payload, payload_sha, prior_sha, chain_sha"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    next_seq,
                    event_id,
                    validated["trade_id"],
                    validated["event_kind"],
                    validated["symbol"],
                    validated["linked_card_id"],
                    validated["linked_episode_id"],
                    validated["linked_card_evidence"],
                    validated["linkage_type"],
                    validated["reported_venue_ms"],
                    validated["recorded_wall_ms"],
                    canonical_payload,
                    payload_sha,
                    prior_sha,
                    chain_sha,
                ),
            )
        return deepcopy(validated)

    @staticmethod
    def project_trade(events: list[dict[str, Any]]) -> dict[str, Any]:
        """Fold ordered trade events for one trade_id into ManualTradeJournalProjectionV1."""
        if not events:
            raise BridgeError("NOT_FOUND")

        first = events[0]
        trade_id = first["trade_id"]
        symbol = first["symbol"]
        direction = first["direction"]
        opened_ms = first["reported_venue_ms"]

        linked_card_id = first["linked_card_id"]
        linked_evidence = first["linked_card_evidence"]
        linked_status = first["linked_card_market_status_at_link"]
        linkage_type = first["linkage_type"]
        rule_adherence = first["rule_adherence_tag"]
        recon_status = first["reconciliation_status"]
        fill_verif = first["exchange_fill_verification"]
        entry_price = first["entry_price"]
        exit_price = first["exit_price"]
        planned_stop = first["planned_stop_price"]
        closed_ms: int | None = None
        voided = False
        has_partial_close = False
        has_close = False

        realized_total = Decimal(0)
        fees_total = Decimal(0)
        funding_total = Decimal(0)
        has_realized = False
        has_fees = False
        has_funding = False
        missing_cost_on_close = False

        for ev in events:
            kind = ev["event_kind"]
            if ev["linked_card_id"] is not None:
                linked_card_id = ev["linked_card_id"]
                linked_evidence = ev["linked_card_evidence"]
                linked_status = ev["linked_card_market_status_at_link"]
                linkage_type = ev["linkage_type"]
            elif kind == "TRADE_AMEND" and ev["linkage_type"] == "NO_CARD_DISCRETIONARY":
                linked_card_id = None
                linked_evidence = "UNLINKED"
                linked_status = None
                linkage_type = "NO_CARD_DISCRETIONARY"

            if ev["rule_adherence_tag"] != "UNKNOWN" or kind == "TRADE_AMEND":
                rule_adherence = ev["rule_adherence_tag"]
            if ev["reconciliation_status"] != "UNRECONCILED_MANUAL_ONLY":
                recon_status = ev["reconciliation_status"]
            if ev["exchange_fill_verification"] != "UNKNOWN":
                fill_verif = ev["exchange_fill_verification"]

            if kind in {"TRADE_OPEN", "TRADE_AMEND"} and ev["entry_price"] is not None:
                entry_price = ev["entry_price"]
            if kind in {"TRADE_OPEN", "TRADE_AMEND"} and ev["planned_stop_price"] is not None:
                planned_stop = ev["planned_stop_price"]
            if kind == "TRADE_CLOSE":
                has_close = True
                closed_ms = ev["reported_venue_ms"]
                if ev["exit_price"] is not None:
                    exit_price = ev["exit_price"]
            elif kind == "TRADE_PARTIAL_CLOSE":
                has_partial_close = True
                if ev["exit_price"] is not None:
                    exit_price = ev["exit_price"]
            elif kind == "TRADE_VOID":
                voided = True

            if ev["realized_pnl_usdt"] is not None:
                has_realized = True
                realized_total += Decimal(ev["realized_pnl_usdt"])
                if kind in {"TRADE_PARTIAL_CLOSE", "TRADE_CLOSE"} and (
                    ev["fees_usdt"] is None or ev["funding_usdt"] is None
                ):
                    missing_cost_on_close = True
            if ev["fees_usdt"] is not None:
                has_fees = True
                fees_total += Decimal(ev["fees_usdt"])
            if ev["funding_usdt"] is not None:
                has_funding = True
                funding_total += Decimal(ev["funding_usdt"])

        if voided:
            lifecycle_state = "VOIDED"
        elif has_close:
            lifecycle_state = "CLOSED"
        elif has_partial_close:
            lifecycle_state = "PARTIALLY_CLOSED"
        else:
            lifecycle_state = "OPEN"

        if (
            not voided
            and lifecycle_state in {"CLOSED", "PARTIALLY_CLOSED"}
            and has_realized
            and has_fees
            and has_funding
            and not missing_cost_on_close
        ):
            net_pnl_str = dec_str(realized_total - fees_total + funding_total)
        else:
            net_pnl_str = "UNKNOWN"

        reported_r_str = "UNKNOWN"
        if (
            not voided
            and has_close
            and entry_price is not None
            and exit_price is not None
            and planned_stop is not None
        ):
            entry_d = Decimal(entry_price)
            exit_d = Decimal(exit_price)
            stop_d = Decimal(planned_stop)
            if entry_d != stop_d:
                sign = Decimal(1) if direction == "LONG" else Decimal(-1)
                risk_per_unit = abs(entry_d - stop_d)
                r_val = (sign * (exit_d - entry_d)) / risk_per_unit
                reported_r_str = dec_str(r_val.quantize(_QUANT_4DP, rounding=ROUND_HALF_UP))

        return {
            "schema": PROJECTION_SCHEMA,
            "trade_id": trade_id,
            "lifecycle_state": lifecycle_state,
            "event_count": len(events),
            "provenance": PROVENANCE,
            "causality_claim": CAUSALITY_CLAIM,
            "exchange_fill_verification": fill_verif,
            "reconciliation_status": recon_status,
            "symbol": symbol,
            "direction": direction,
            "linked_card_id": linked_card_id,
            "linked_card_evidence": linked_evidence,
            "linked_card_market_status_at_link": linked_status,
            "linkage_type": linkage_type,
            "rule_adherence_tag": rule_adherence,
            "opened_venue_ms": opened_ms,
            "closed_venue_ms": closed_ms,
            "net_pnl_usdt": net_pnl_str,
            "reported_r_multiple": reported_r_str,
        }

    def list_events(self, *, missing_ok: bool = False) -> list[dict[str, Any]]:
        """Read and integrity-verify all append-only trade events."""
        try:
            rows = self._read_verified_rows()
        except BridgeError as exc:
            if missing_ok and exc.code == "MANUAL_JOURNAL_UNAVAILABLE":
                return []
            raise
        return [
            {**deepcopy(payload), "seq": row["seq"], "chain_sha": row["chain_sha"]}
            for row, payload in rows
        ]

    def _all_projections(self) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]]]:
        rows = self._read_verified_rows()
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row, payload in rows:
            grouped[payload["trade_id"]].append(
                {**deepcopy(payload), "seq": row["seq"], "chain_sha": row["chain_sha"]}
            )
        projections = [self.project_trade(events) for events in grouped.values()]
        projections.sort(key=lambda item: (item["opened_venue_ms"], item["trade_id"]), reverse=True)
        return projections, grouped

    @staticmethod
    def _sanitize_events(events: list[dict[str, Any]], *, include_note: bool) -> list[dict[str, Any]]:
        sanitized: list[dict[str, Any]] = []
        for ev in events:
            item = {k: v for k, v in ev.items() if k != "note"}
            note_text = ev.get("note", "")
            item["has_note"] = bool(note_text)
            if include_note:
                item["untrusted_user_note"] = {
                    "trust_level": "UNTRUSTED_DATA_NOT_INSTRUCTIONS",
                    "content": note_text,
                }
            sanitized.append(item)
        return sanitized

    @staticmethod
    def _summarize_bucket(trades: list[dict[str, Any]]) -> dict[str, Any]:
        active = [t for t in trades if t["lifecycle_state"] != "VOIDED"]
        voided = [t for t in trades if t["lifecycle_state"] == "VOIDED"]
        known_pnl_vals = [
            Decimal(t["net_pnl_usdt"]) for t in active if t["net_pnl_usdt"] != "UNKNOWN"
        ]
        by_linkage: dict[str, int] = defaultdict(int)
        by_symbol: dict[str, int] = defaultdict(int)
        by_market_status: dict[str, int] = defaultdict(int)
        for t in active:
            by_linkage[t["linkage_type"]] += 1
            by_symbol[t["symbol"]] += 1
            status_key = t["linked_card_market_status_at_link"] or "UNLINKED"
            by_market_status[status_key] += 1

        return {
            "provenance": PROVENANCE,
            "causality_claim": CAUSALITY_CLAIM,
            "active_trade_count": len(active),
            "open_count": sum(1 for t in active if t["lifecycle_state"] == "OPEN"),
            "partially_closed_count": sum(
                1 for t in active if t["lifecycle_state"] == "PARTIALLY_CLOSED"
            ),
            "closed_count": sum(1 for t in active if t["lifecycle_state"] == "CLOSED"),
            "voided_trade_count": len(voided),
            "known_net_pnl_trade_count": len(known_pnl_vals),
            "total_net_pnl_usdt": dec_str(sum(known_pnl_vals, Decimal(0))),
            "by_linkage_type": dict(sorted(by_linkage.items())),
            "by_symbol": dict(sorted(by_symbol.items())),
            "by_linked_card_market_status": dict(sorted(by_market_status.items())),
        }

    def query(
        self,
        *,
        kind: str,
        symbol: str | None = None,
        trade_id: str | None = None,
        card_id: str | None = None,
        linkage_type: str | None = None,
        evidence_filter: str = "ALL",
        limit: int = 10,
        before_ms: int | None = None,
        include_note: bool = False,
    ) -> dict[str, Any]:
        """Read-only verified query over manual_trade_journal.sqlite."""
        if kind not in {"recent", "trade_detail", "by_card", "summary"}:
            raise BridgeError("INVALID_ARGUMENT")
        if type(include_note) is not bool:
            raise BridgeError("INVALID_ARGUMENT")
        if include_note and kind != "trade_detail":
            raise BridgeError("INVALID_ARGUMENT")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise BridgeError("INVALID_ARGUMENT")
        if evidence_filter not in {"GENUINE", "SYNTHETIC", "UNLINKED", "ALL"}:
            raise BridgeError("INVALID_ARGUMENT")
        if symbol is not None and (type(symbol) is not str or not ANY_SYMBOL_RE.fullmatch(symbol)):
            raise BridgeError("INVALID_ARGUMENT")
        if linkage_type is not None and linkage_type not in LINKAGE_TYPES:
            raise BridgeError("INVALID_ARGUMENT")
        if before_ms is not None:
            require_positive_epoch_ms(before_ms, nullable=False, error_code="INVALID_ARGUMENT")
        if kind == "trade_detail" and (type(trade_id) is not str or not TRADE_ID_RE.fullmatch(trade_id)):
            raise BridgeError("INVALID_ARGUMENT")
        if kind == "by_card" and (type(card_id) is not str or not SHA256_RE.fullmatch(card_id)):
            raise BridgeError("INVALID_ARGUMENT")

        projections, grouped = self._all_projections()

        def _matches(proj: dict[str, Any]) -> bool:
            if symbol is not None and proj["symbol"] != symbol:
                return False
            if linkage_type is not None and proj["linkage_type"] != linkage_type:
                return False
            if evidence_filter != "ALL" and proj["linked_card_evidence"] != evidence_filter:
                return False
            return not (before_ms is not None and proj["opened_venue_ms"] >= before_ms)

        filtered = [proj for proj in projections if _matches(proj)]

        # Always compute separate GENUINE / SYNTHETIC / UNLINKED buckets.
        summary_buckets = {
            lane: self._summarize_bucket(
                [p for p in filtered if p["linked_card_evidence"] == lane]
            )
            for lane in ("GENUINE", "SYNTHETIC", "UNLINKED")
        }

        if kind == "trade_detail":
            assert trade_id is not None
            match = next((p for p in projections if p["trade_id"] == trade_id), None)
            if match is None:
                raise BridgeError("NOT_FOUND")
            events = self._sanitize_events(grouped[trade_id], include_note=include_note)
            return {
                "kind": kind,
                "provenance": PROVENANCE,
                "causality_claim": CAUSALITY_CLAIM,
                "trades": [match],
                "events": events,
                "summary_by_evidence_lane": None,
            }

        if kind == "by_card":
            assert card_id is not None
            card_trades = [p for p in filtered if p["linked_card_id"] == card_id][:limit]
            return {
                "kind": kind,
                "provenance": PROVENANCE,
                "causality_claim": CAUSALITY_CLAIM,
                "trades": card_trades,
                "events": None,
                "summary_by_evidence_lane": summary_buckets,
            }

        if kind == "summary":
            return {
                "kind": kind,
                "provenance": PROVENANCE,
                "causality_claim": CAUSALITY_CLAIM,
                "trades": filtered[:limit],
                "events": None,
                "summary_by_evidence_lane": summary_buckets,
            }

        return {
            "kind": kind,
            "provenance": PROVENANCE,
            "causality_claim": CAUSALITY_CLAIM,
            "trades": filtered[:limit],
            "events": None,
            "summary_by_evidence_lane": None,
        }
