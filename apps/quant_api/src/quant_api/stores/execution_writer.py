"""Single-writer SQLite persistence for execution/trade_execution.sqlite."""

from __future__ import annotations

import hashlib
import itertools
import json
import operator
import os
import sqlite3
import time
import weakref
from collections import Counter
from collections.abc import Sequence
from contextlib import contextmanager, nullcontext
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant_core.execution_kernel import (
    ExecutionEventLedger,
    ExecutionLiftResult,
    FillEvent,
    FundingEvent,
    IntentEvent,
    MarkoutEvent,
    OrderEvent,
    ReconciliationEvent,
    RiskStateEvent,
)

from ..schemas import amount
from ._sqlite import dump_canonical_json as _dump
from ._sqlite import init_domain_db, open_domain_ro, open_domain_rw
from .execution_schema import (
    EXECUTION_APP_ID,
    EXECUTION_DDL,
    EXECUTION_USER_VERSION,
    row_to_command_execution,
)

_EMPTY_SHA256 = hashlib.sha256(b"").digest()
_JSONL_RACY_GUARD_NS = 50_000_000  # 50 ms guard against same-tick filesystem timestamp collisions
_JSONL_READ_CHUNK = 262_144
_STREAM_ID_GETTERS: dict[str, Any] = {
    "intent_events": operator.attrgetter("intent_id"),
    "order_events": operator.attrgetter("event_id"),
    "fill_events": operator.attrgetter("fill_id"),
    "funding_events": operator.attrgetter("settlement_id"),
    "reconciliation_events": operator.attrgetter("reconcile_id"),
    "risk_state_events": operator.attrgetter("event_id"),
}
_TL_NAME_GETTER = operator.itemgetter(0)


class ExecutionStore:
    """Exclusive single-writer SQLite store owned by quant-execution-worker (DELETE journal)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._sync_cursor: dict[str, Any] | None = None
        self._tx_pending_cursors: dict[int, list[dict[str, Any] | None]] = {}
        init_domain_db(
            path,
            app_id=EXECUTION_APP_ID,
            user_version=EXECUTION_USER_VERSION,
            ddl=EXECUTION_DDL,
        )

    def _file_inode(self) -> tuple[int, int] | None:
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return (st.st_dev, st.st_ino)

    @staticmethod
    def _inspect_jsonl_state(
        ledger: ExecutionEventLedger,
        *,
        prev_jsonl_state: tuple[int, int, int, bool, int, int, bytes] | None = None,
        prev_stat_trusted: bool = False,
    ) -> tuple[int, int, int, bool, int, int, bytes, bytes | None, bool] | None:
        """Return (dev, ino, size, ends_nl, mtime_ns, ctime_ns, full_sha, prefix_sha, stat_trusted).

        Uses single-pass SHA-256 with hash-state cloning at ``prev_size`` (never hashing common
        prefix bytes twice). Follows racy-git semantics: a stat tuple is only marked
        ``stat_trusted`` if the file's timestamps were already at least 50 ms old *before* the
        verified hash read began (and unchanged on ``fstat`` after reading). Only a previously
        ``stat_trusted`` snapshot with matching (dev, ino, size, mtime_ns, ctime_ns) may reuse
        its verified digest without re-reading.
        """
        jpath = getattr(ledger, "_jsonl_path", None)
        if jpath is None:
            return None
        try:
            st = os.stat(jpath)
        except OSError:
            return None
        prefix_size = prev_jsonl_state[2] if prev_jsonl_state is not None else None
        if st.st_size == 0:
            now_ns = time.time_ns()
            newest_ns = max(st.st_mtime_ns, st.st_ctime_ns)
            stat_trusted = newest_ns <= now_ns and (now_ns - newest_ns) >= _JSONL_RACY_GUARD_NS
            prefix_sha = _EMPTY_SHA256 if prefix_size == 0 else None
            return (
                st.st_dev,
                st.st_ino,
                0,
                True,
                st.st_mtime_ns,
                st.st_ctime_ns,
                _EMPTY_SHA256,
                prefix_sha,
                stat_trusted,
            )
        if (
            prev_stat_trusted
            and prev_jsonl_state is not None
            and prev_jsonl_state[3]
            and st.st_dev == prev_jsonl_state[0]
            and st.st_ino == prev_jsonl_state[1]
            and st.st_size == prev_jsonl_state[2]
            and st.st_mtime_ns == prev_jsonl_state[4]
            and st.st_ctime_ns == prev_jsonl_state[5]
        ):
            prev_sha = prev_jsonl_state[6]
            return (
                st.st_dev,
                st.st_ino,
                st.st_size,
                True,
                st.st_mtime_ns,
                st.st_ctime_ns,
                prev_sha,
                prev_sha,
                True,
            )
        try:
            before_read_ns = time.time_ns()
            h = hashlib.sha256()
            prefix_sha: bytes | None = None
            need_split = prefix_size is not None and 0 < prefix_size < st.st_size
            prefix_rem = prefix_size if need_split and prefix_size is not None else 0
            if prefix_size == 0:
                prefix_sha = _EMPTY_SHA256
            last_byte = b""
            with open(jpath, "rb") as fh:
                if need_split:
                    while prefix_rem > 0:
                        chunk = fh.read(min(_JSONL_READ_CHUNK, prefix_rem))
                        if not chunk:
                            break
                        h.update(chunk)
                        last_byte = chunk[-1:]
                        prefix_rem -= len(chunk)
                    if prefix_rem == 0:
                        prefix_sha = h.copy().digest()
                while True:
                    chunk = fh.read(_JSONL_READ_CHUNK)
                    if not chunk:
                        break
                    h.update(chunk)
                    last_byte = chunk[-1:]
                st_end = os.fstat(fh.fileno())
        except OSError:
            return None
        full_sha = h.digest()
        if prefix_size == st_end.st_size:
            prefix_sha = full_sha
        newest_ns = max(st_end.st_mtime_ns, st_end.st_ctime_ns)
        stat_trusted = (
            st_end.st_dev == st.st_dev
            and st_end.st_ino == st.st_ino
            and st_end.st_size == st.st_size
            and st_end.st_mtime_ns == st.st_mtime_ns
            and st_end.st_ctime_ns == st.st_ctime_ns
            and newest_ns <= before_read_ns
            and (before_read_ns - newest_ns) >= _JSONL_RACY_GUARD_NS
        )
        return (
            st_end.st_dev,
            st_end.st_ino,
            st_end.st_size,
            last_byte == b"\n",
            st_end.st_mtime_ns,
            st_end.st_ctime_ns,
            full_sha,
            prefix_sha,
            stat_trusted,
        )

    @classmethod
    def _stream_prefix_digest(
        cls,
        streams_view: dict[str, Sequence[Any]],
        raw_tl: Sequence[Any],
        tl_is_tuples: bool,
        stream_names: tuple[str, ...],
        lens: dict[str, int],
        tl_len: int,
    ) -> bytes:
        """Compute exact cryptographic digest over every synced stream event ID and timeline prefix."""
        h = hashlib.sha256()
        for name in stream_names:
            n = lens[name]
            h.update(f"{name}:{n}\x00".encode("ascii"))
            if n > 0:
                seq = streams_view[name]
                items = seq if n == len(seq) else itertools.islice(seq, n)
                getter = _STREAM_ID_GETTERS.get(name)
                if getter is not None:
                    h.update("\x1f".join(map(getter, items)).encode("utf-8"))
                else:
                    h.update(
                        "\x1f".join(f"{e.fill_id}\x1d{e.horizon_ms}" for e in items).encode("utf-8")
                    )
            h.update(b"\x1e")
        h.update(f"tl:{tl_len}\x00".encode("ascii"))
        if tl_len > 0:
            tl_items = raw_tl if tl_len == len(raw_tl) else itertools.islice(raw_tl, tl_len)
            if tl_is_tuples:
                h.update("\x1f".join(map(_TL_NAME_GETTER, tl_items)).encode("ascii"))
            else:
                h.update("\x1f".join(tl_items).encode("ascii"))
        return h.digest()

    @staticmethod
    def _ledger_stream_views(
        ledger: ExecutionEventLedger,
    ) -> tuple[dict[str, Sequence[Any]], Sequence[Any], bool]:
        """Access internal append-only lists directly when available to avoid O(N) tuple copies."""
        if getattr(ledger, "_intent_events", None) is not None:
            streams: dict[str, Sequence[Any]] = {
                "intent_events": ledger._intent_events,
                "order_events": ledger._order_events,
                "fill_events": ledger._fill_events,
                "markout_events": ledger._markout_events,
                "funding_events": ledger._funding_events,
                "reconciliation_events": ledger._reconciliation_events,
                "risk_state_events": ledger._risk_state_events,
            }
            return streams, ledger._append_timeline, True
        return (
            {
                "intent_events": ledger.intent_events,
                "order_events": ledger.order_events,
                "fill_events": ledger.fill_events,
                "markout_events": ledger.markout_events,
                "funding_events": ledger.funding_events,
                "reconciliation_events": ledger.reconciliation_events,
                "risk_state_events": ledger.risk_state_events,
            },
            ledger.processing_streams,
            False,
        )

    @staticmethod
    def _event_boundary_id(stream_name: str, ev: Any) -> Any:
        if stream_name == "intent_events":
            return ev.intent_id
        if stream_name == "order_events":
            return ev.event_id
        if stream_name == "fill_events":
            return ev.fill_id
        if stream_name == "markout_events":
            return (ev.fill_id, ev.horizon_ms)
        if stream_name == "funding_events":
            return ev.settlement_id
        if stream_name == "reconciliation_events":
            return ev.reconcile_id
        return ev.event_id

    @staticmethod
    def _db_replay_watermark(conn: sqlite3.Connection) -> tuple[int, int, str]:
        row = conn.execute(
            """SELECT COUNT(*),
                      COALESCE(MAX(seq), 0),
                      COALESCE(
                          (SELECT table_name || ':' || record_id
                           FROM ledger_replay_log
                           ORDER BY seq DESC
                           LIMIT 1),
                          ''
                      )
               FROM ledger_replay_log"""
        ).fetchone()
        return (int(row[0]), int(row[1]), str(row[2]))

    def _active_cursor(self, conn: sqlite3.Connection) -> dict[str, Any] | None:
        pending = self._tx_pending_cursors.get(id(conn))
        if pending:
            return pending[-1]
        return self._sync_cursor

    def _stage_cursor(self, conn: sqlite3.Connection, cursor: dict[str, Any] | None) -> None:
        pending = self._tx_pending_cursors.get(id(conn))
        if pending is not None:
            pending.append(cursor)
        else:
            # External connection not managed by write(); never publish an uncommitted cursor.
            self._sync_cursor = None

    @contextmanager
    def write(self, *, initial: bool = False):
        pending: list[dict[str, Any] | None] = []
        conn_key: int | None = None
        committed = False
        try:
            with open_domain_rw(
                self.path,
                app_id=EXECUTION_APP_ID,
                user_version=EXECUTION_USER_VERSION,
                initial=initial,
            ) as db:
                conn_key = id(db)
                self._tx_pending_cursors[conn_key] = pending
                yield db
            committed = True
        finally:
            if conn_key is not None:
                self._tx_pending_cursors.pop(conn_key, None)
            if committed and pending:
                self._sync_cursor = pending[-1]

    @contextmanager
    def read(self):
        with open_domain_ro(
            self.path,
            app_id=EXECUTION_APP_ID,
            user_version=EXECUTION_USER_VERSION,
            row_factory=sqlite3.Row,
        ) as db:
            yield db

    def _tx(self, db: sqlite3.Connection | None):
        return nullcontext(db) if db is not None else self.write()

    def save_worker_state(
        self, state: dict[str, Any], *, db: sqlite3.Connection | None = None
    ) -> None:
        with self._tx(db) as conn:
            conn.execute(
                """INSERT INTO worker_state (
                     id, trade_mode, account_state, connection_epoch,
                     cash_usdt, total_fees_usdt, total_funding_usdt,
                     day_start_nav_usdt, current_nav_usdt,
                     external_cashflows_total_usdt, external_cashflows_today_usdt,
                     daily_loss_tier, daily_loss_used_pct, daily_loss_limit_pct,
                     kill_switch_armed, last_utc_day,
                     positions_json, active_risk_locks_json, sticky_halt_reasons_json,
                     open_orders_json, heartbeat_ms, updated_ms
                   ) VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                     trade_mode=excluded.trade_mode,
                     account_state=excluded.account_state,
                     connection_epoch=excluded.connection_epoch,
                     cash_usdt=excluded.cash_usdt,
                     total_fees_usdt=excluded.total_fees_usdt,
                     total_funding_usdt=excluded.total_funding_usdt,
                     day_start_nav_usdt=excluded.day_start_nav_usdt,
                     current_nav_usdt=excluded.current_nav_usdt,
                     external_cashflows_total_usdt=excluded.external_cashflows_total_usdt,
                     external_cashflows_today_usdt=excluded.external_cashflows_today_usdt,
                     daily_loss_tier=excluded.daily_loss_tier,
                     daily_loss_used_pct=excluded.daily_loss_used_pct,
                     daily_loss_limit_pct=excluded.daily_loss_limit_pct,
                     kill_switch_armed=excluded.kill_switch_armed,
                     last_utc_day=excluded.last_utc_day,
                     positions_json=excluded.positions_json,
                     active_risk_locks_json=excluded.active_risk_locks_json,
                     sticky_halt_reasons_json=excluded.sticky_halt_reasons_json,
                     open_orders_json=excluded.open_orders_json,
                     heartbeat_ms=excluded.heartbeat_ms,
                     updated_ms=excluded.updated_ms""",
                (
                    state["trade_mode"],
                    state["account_state"],
                    int(state["connection_epoch"]),
                    str(state["cash_usdt"]),
                    str(state["total_fees_usdt"]),
                    str(state["total_funding_usdt"]),
                    str(state["day_start_nav_usdt"]),
                    str(state["current_nav_usdt"]),
                    str(state["external_cashflows_total_usdt"]),
                    str(state["external_cashflows_today_usdt"]),
                    state["daily_loss_tier"],
                    str(state["daily_loss_used_pct"]),
                    str(state["daily_loss_limit_pct"]),
                    1 if state["kill_switch_armed"] else 0,
                    state["last_utc_day"],
                    _dump(state["positions"]),
                    _dump(state["active_risk_locks"]),
                    _dump(state["sticky_halt_reasons"]),
                    _dump(state["open_orders"]),
                    int(state["heartbeat_ms"]),
                    int(state["updated_ms"]),
                ),
            )

    def sync_ledger(
        self, ledger: ExecutionEventLedger, *, db: sqlite3.Connection | None = None
    ) -> None:
        """Persist all newly appended 6-table telemetry + RiskStateEvent rows idempotently.

        Advances incrementally from the validated high-water cursor when the SQLite replay log,
        stream boundary IDs, and optional JSONL backing file (inode/size/newline boundary) all
        match; falls back automatically to a full idempotent scan on any mismatch, truncation,
        rotation, replacement, or transaction rollback.
        """
        with self._tx(db) as conn:
            db_inode = self._file_inode()
            db_wm = self._db_replay_watermark(conn)
            cursor = self._active_cursor(conn)
            prev_jsonl_state = cursor["jsonl_state"] if cursor is not None else None
            prev_stat_trusted = bool(cursor.get("jsonl_stat_trusted")) if cursor is not None else False
            jsonl_state = self._inspect_jsonl_state(
                ledger,
                prev_jsonl_state=prev_jsonl_state,
                prev_stat_trusted=prev_stat_trusted,
            )
            streams_view, raw_tl, tl_is_tuples = self._ledger_stream_views(ledger)
            stream_names = (
                "intent_events",
                "order_events",
                "fill_events",
                "markout_events",
                "funding_events",
                "reconciliation_events",
                "risk_state_events",
            )
            cur_lens = {name: len(streams_view[name]) for name in stream_names}
            cur_tl_len = len(raw_tl)
            tl_last = (
                (raw_tl[-1][0] if tl_is_tuples else raw_tl[-1]) if cur_tl_len > 0 else None
            )

            use_incremental = False
            if cursor is not None and db_inode is not None:
                prev_ledger_ref = cursor.get("ledger_ref")
                same_ledger = prev_ledger_ref is not None and prev_ledger_ref() is ledger
                jsonl_ok = (
                    (jsonl_state is None and cursor["jsonl_state"] is None)
                    or (
                        jsonl_state is not None
                        and cursor["jsonl_state"] is not None
                        and jsonl_state[3]
                        and jsonl_state[0] == cursor["jsonl_state"][0]
                        and jsonl_state[1] == cursor["jsonl_state"][1]
                        and jsonl_state[2] >= cursor["jsonl_state"][2]
                        and jsonl_state[7] is not None
                        and jsonl_state[7] == cursor["jsonl_state"][6]
                    )
                )
                prev_tl_entry = (
                    (raw_tl[cursor["tl_len"] - 1][0] if tl_is_tuples else raw_tl[cursor["tl_len"] - 1])
                    if 0 < cursor["tl_len"] <= cur_tl_len
                    else None
                )
                if (
                    same_ledger
                    and cursor["db_inode"] == db_inode
                    and cursor["db_wm"] == db_wm
                    and jsonl_ok
                    and cur_tl_len >= cursor["tl_len"]
                    and (cursor["tl_len"] == 0 or prev_tl_entry == cursor["tl_last"])
                    and all(cur_lens[n] >= cursor["lens"][n] for n in stream_names)
                    and all(
                        cursor["lens"][n] == 0
                        or self._event_boundary_id(n, streams_view[n][cursor["lens"][n] - 1])
                        == cursor["last_ids"][n]
                        for n in stream_names
                    )
                    and self._stream_prefix_digest(
                        streams_view,
                        raw_tl,
                        tl_is_tuples,
                        stream_names,
                        cursor["lens"],
                        cursor["tl_len"],
                    )
                    == cursor["prefix_digest"]
                ):
                    use_incremental = True

            if use_incremental and cursor is not None:
                offsets = cursor["lens"]
                tl_offset = cursor["tl_len"]
                if (
                    tl_offset == cur_tl_len
                    and all(offsets[n] == cur_lens[n] for n in stream_names)
                ):
                    # No new events appended; refresh jsonl state/trust if changed with valid prefix.
                    saved_jsonl = jsonl_state[:7] if jsonl_state is not None else None
                    saved_trusted = bool(jsonl_state[8]) if jsonl_state is not None else False
                    if saved_jsonl != cursor["jsonl_state"] or saved_trusted != bool(
                        cursor.get("jsonl_stat_trusted")
                    ):
                        self._stage_cursor(
                            conn,
                            {
                                **cursor,
                                "jsonl_state": saved_jsonl,
                                "jsonl_stat_trusted": saved_trusted,
                            },
                        )
                    return
                new_streams_slice = (
                    [entry[0] for entry in raw_tl[tl_offset:]]
                    if tl_is_tuples
                    else raw_tl[tl_offset:]
                )
                expected_tl = {
                    "order_events": cur_lens["order_events"] - offsets["order_events"],
                    "fill_events": cur_lens["fill_events"] - offsets["fill_events"],
                    "risk_state_events": cur_lens["risk_state_events"] - offsets["risk_state_events"],
                }
                counts_tl = Counter(new_streams_slice)
                if any(counts_tl.get(k, 0) != v for k, v in expected_tl.items()) or set(
                    counts_tl
                ).difference(expected_tl):
                    use_incremental = False
            if not use_incremental:
                offsets = {n: 0 for n in stream_names}
                tl_offset = 0
                new_streams_slice = (
                    [entry[0] for entry in raw_tl] if tl_is_tuples else raw_tl
                )

            timeline: dict[str, list[tuple[str, str, str]]] = {
                "order_events": [],
                "fill_events": [],
                "risk_state_events": [],
            }
            for ev in streams_view["intent_events"][offsets["intent_events"] :]:
                payload = _dump(ev)
                conn.execute(
                    """INSERT OR IGNORE INTO intent_events (
                         intent_id, pair_id, signal_id, symbol, side, intent_kind,
                         origin_ms, admission_status, reject_code, payload_json
                       ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        ev.intent_id,
                        ev.pair_id,
                        ev.signal_id,
                        ev.symbol,
                        ev.side,
                        ev.intent_kind,
                        ev.origin_ms,
                        ev.admission_status,
                        ev.reject_code,
                        payload,
                    ),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO ledger_replay_log(table_name,record_id,payload_json) VALUES (?,?,?)",
                    ("intent_events", ev.intent_id, payload),
                )
            for ev in streams_view["order_events"][offsets["order_events"] :]:
                payload = _dump(ev)
                conn.execute(
                    """INSERT OR IGNORE INTO order_events (
                         event_id, intent_id, client_order_id, event_seq, event_type,
                         order_state, local_utc_ns, payload_json
                       ) VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        ev.event_id,
                        ev.intent_id,
                        ev.client_order_id,
                        ev.event_seq,
                        ev.event_type,
                        ev.order_state,
                        ev.local_utc_ns,
                        payload,
                    ),
                )
                timeline["order_events"].append(("order_events", ev.event_id, payload))
            for ev in streams_view["fill_events"][offsets["fill_events"] :]:
                payload = _dump(ev)
                conn.execute(
                    """INSERT OR IGNORE INTO fill_events (
                         fill_id, intent_id, client_order_id, pair_id, fill_ns,
                         fill_px, fill_qty, fee_usdt, slippage_bps, payload_json
                       ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        ev.fill_id,
                        ev.intent_id,
                        ev.client_order_id,
                        ev.pair_id,
                        ev.fill_ns,
                        str(ev.fill_px),
                        str(ev.fill_qty),
                        str(ev.fee_usdt),
                        str(ev.slippage_bps),
                        payload,
                    ),
                )
                timeline["fill_events"].append(("fill_events", ev.fill_id, payload))
            for ev in streams_view["markout_events"][offsets["markout_events"] :]:
                payload = _dump(ev)
                conn.execute(
                    """INSERT OR IGNORE INTO markout_events (fill_id, horizon_ms, valid, payload_json)
                       VALUES (?,?,?,?)""",
                    (ev.fill_id, ev.horizon_ms, 1 if ev.valid else 0, payload),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO ledger_replay_log(table_name,record_id,payload_json) VALUES (?,?,?)",
                    ("markout_events", f"{ev.fill_id}:{ev.horizon_ms}", payload),
                )
            for ev in streams_view["funding_events"][offsets["funding_events"] :]:
                payload = _dump(ev)
                conn.execute(
                    """INSERT OR IGNORE INTO funding_events (
                         settlement_id, symbol, settlement_ns, observed_funding, payload_json
                       ) VALUES (?,?,?,?,?)""",
                    (
                        ev.settlement_id,
                        ev.symbol,
                        ev.settlement_ns,
                        str(ev.observed_funding),
                        payload,
                    ),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO ledger_replay_log(table_name,record_id,payload_json) VALUES (?,?,?)",
                    ("funding_events", ev.settlement_id, payload),
                )
            for ev in streams_view["reconciliation_events"][offsets["reconciliation_events"] :]:
                payload = _dump(ev)
                conn.execute(
                    """INSERT OR IGNORE INTO reconciliation_events (
                         reconcile_id, checkpoint_ns, connection_epoch, severity,
                         action, resolved, payload_json
                       ) VALUES (?,?,?,?,?,?,?)""",
                    (
                        ev.reconcile_id,
                        ev.checkpoint_ns,
                        ev.connection_epoch,
                        ev.severity,
                        ev.action,
                        1 if ev.resolved else 0,
                        payload,
                    ),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO ledger_replay_log(table_name,record_id,payload_json) VALUES (?,?,?)",
                    ("reconciliation_events", ev.reconcile_id, payload),
                )
            for ev in streams_view["risk_state_events"][offsets["risk_state_events"] :]:
                payload = _dump(ev)
                conn.execute(
                    """INSERT OR IGNORE INTO risk_state_events (
                         event_id, event_ns, event_kind, lock_name, reason, payload_json
                       ) VALUES (?,?,?,?,?,?)""",
                    (
                        ev.event_id,
                        ev.event_ns,
                        ev.event_kind,
                        ev.lock_name,
                        ev.reason,
                        payload,
                    ),
                )
                timeline["risk_state_events"].append(("risk_state_events", ev.event_id, payload))

            # A single cycle can interleave fills, replacement protection and risk events.
            # Grouping by SQL table here would manufacture a clock regression on restart.
            if new_streams_slice:
                streams = {name: iter(rows) for name, rows in timeline.items()}
                conn.executemany(
                    "INSERT OR IGNORE INTO ledger_replay_log(table_name,record_id,payload_json) VALUES (?,?,?)",
                    (next(streams[name]) for name in new_streams_slice),
                )

            if db_inode is not None:
                post_wm = self._db_replay_watermark(conn)
                try:
                    lref: Any = weakref.ref(ledger)
                except TypeError:
                    lref = None
                self._stage_cursor(
                    conn,
                    {
                        "ledger_ref": lref,
                        "db_inode": db_inode,
                        "db_wm": post_wm,
                        "jsonl_state": jsonl_state[:7] if jsonl_state is not None else None,
                        "jsonl_stat_trusted": bool(jsonl_state[8]) if jsonl_state is not None else False,
                        "lens": cur_lens,
                        "last_ids": {
                            n: (
                                self._event_boundary_id(n, streams_view[n][-1])
                                if cur_lens[n] > 0
                                else None
                            )
                            for n in stream_names
                        },
                        "tl_len": cur_tl_len,
                        "tl_last": tl_last,
                        "prefix_digest": self._stream_prefix_digest(
                            streams_view,
                            raw_tl,
                            tl_is_tuples,
                            stream_names,
                            cur_lens,
                            cur_tl_len,
                        ),
                    },
                )

    def load_ledger(self) -> ExecutionEventLedger:
        """Reconstruct canonical ExecutionEventLedger from durable SQLite replay log."""
        ledger = ExecutionEventLedger()
        with self.read() as db:
            rows = db.execute(
                "SELECT table_name, payload_json FROM ledger_replay_log ORDER BY seq ASC"
            ).fetchall()
        for row in rows:
            table = row["table_name"]
            data = json.loads(row["payload_json"])
            if table == "intent_events":
                ledger.append_intent(IntentEvent(**data))
            elif table == "order_events":
                ledger.append_order(OrderEvent(**data))
            elif table == "fill_events":
                ledger.append_fill(FillEvent(**data))
            elif table == "markout_events":
                ledger.append_markout(MarkoutEvent(**data))
            elif table == "funding_events":
                ledger.append_funding(FundingEvent(**data))
            elif table == "reconciliation_events":
                ledger.append_reconciliation(ReconciliationEvent(**data))
            elif table == "risk_state_events":
                ledger.append_risk_state(RiskStateEvent(**data))
        return ledger

    def record_command_execution(
        self,
        *,
        idempotency_key: str,
        command_id: str,
        command_type: str,
        status: str,
        processed_ms: int,
        result: dict[str, Any],
        db: sqlite3.Connection | None = None,
    ) -> None:
        with self._tx(db) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO command_executions (
                     idempotency_key, command_id, command_type, status, processed_ms, result_json
                   ) VALUES (?,?,?,?,?,?)""",
                (idempotency_key, command_id, command_type, status, processed_ms, _dump(result)),
            )

    def get_command_execution(self, idempotency_key: str) -> dict[str, Any] | None:
        """Return a previously persisted command execution by idempotency_key, if any."""
        with self.read() as db:
            row = db.execute(
                """SELECT idempotency_key, command_id, command_type, status, processed_ms, result_json
                   FROM command_executions WHERE idempotency_key=?""",
                (idempotency_key,),
            ).fetchone()
        return None if row is None else row_to_command_execution(row)

    def get_executed_idempotency_keys(self, idempotency_keys: Sequence[str]) -> set[str]:
        """Return the subset of ``idempotency_keys`` already committed in ``command_executions``."""
        keys = list(dict.fromkeys(idempotency_keys))
        if not keys:
            return set()
        placeholders = ",".join("?" for _ in keys)
        with self.read() as db:
            rows = db.execute(
                f"SELECT idempotency_key FROM command_executions WHERE idempotency_key IN ({placeholders})",
                keys,
            ).fetchall()
        return {str(r["idempotency_key"]) for r in rows}

    def commit_atomic(
        self,
        *,
        ledger: ExecutionEventLedger,
        worker_state: dict[str, Any],
        command_execution: dict[str, Any] | None = None,
        pending_actions: Sequence[dict[str, Any]] = (),
        execution_lifts: Sequence[dict[str, Any]] = (),
        transition_overdue_before_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        """Commit ledger delta, staged side-tables, overdue transitions, worker_state, and command receipt in ONE SQLite tx."""
        with self.write() as db:
            self.sync_ledger(ledger, db=db)
            for action in pending_actions:
                self.upsert_pending_action(**action, db=db)
            for lift_rec in execution_lifts:
                self.record_execution_lift(**lift_rec, db=db)
            moved_overdue = (
                self.transition_overdue_pending_actions(transition_overdue_before_ms, db=db)
                if transition_overdue_before_ms is not None
                else []
            )
            self.save_worker_state(worker_state, db=db)
            if "pilot" in worker_state:
                db.execute(
                    "INSERT INTO pilot_checkpoint VALUES (1, ?) ON CONFLICT(id) DO UPDATE "
                    "SET snapshot_json=excluded.snapshot_json",
                    (_dump(worker_state["pilot"]),),
                )
            elif (
                worker_state["trade_mode"] == "SIMULATION"
                and worker_state.get("loaded_active_config_version") is not None
            ):
                # A flat, catalog-backed restart without a primary retires its checkpoint.
                db.execute("DELETE FROM pilot_checkpoint WHERE id=1")
            if command_execution is not None:
                cmd_exec = dict(command_execution)
                if (
                    transition_overdue_before_ms is not None
                    and isinstance(cmd_exec.get("result"), dict)
                    and "overdue_moved_to_manual_review" in cmd_exec["result"]
                ):
                    cmd_exec["result"] = {
                        **cmd_exec["result"],
                        "overdue_moved_to_manual_review": len(moved_overdue),
                    }
                self.record_command_execution(**cmd_exec, db=db)
        return moved_overdue

    def upsert_pending_action(
        self,
        *,
        action_id: str,
        episode_id: str,
        revision: int,
        symbol: str,
        direction: str,
        status: str,
        expires_ms: int,
        now_ms: int,
        snooze_until_ms: int | None = None,
        detail: dict[str, Any] | None = None,
        db: sqlite3.Connection | None = None,
    ) -> None:
        with self._tx(db) as conn:
            conn.execute(
                """INSERT INTO pending_user_actions (
                     action_id, episode_id, revision, symbol, direction, status,
                     expires_ms, snooze_until_ms, created_ms, updated_ms, detail_json
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(action_id) DO UPDATE SET
                     status=excluded.status,
                     expires_ms=excluded.expires_ms,
                     snooze_until_ms=excluded.snooze_until_ms,
                     updated_ms=excluded.updated_ms,
                     detail_json=excluded.detail_json""",
                (
                    action_id,
                    episode_id,
                    revision,
                    symbol,
                    direction,
                    status,
                    expires_ms,
                    snooze_until_ms,
                    now_ms,
                    now_ms,
                    _dump(detail or {}),
                ),
            )

    def transition_overdue_pending_actions(
        self, now_ms: int, *, db: sqlite3.Connection | None = None
    ) -> list[dict[str, Any]]:
        """Move overdue PENDING_USER_ACTION rows to MANUAL_REVIEW upon restart/reconcile."""
        moved: list[dict[str, Any]] = []
        with self._tx(db) as conn:
            rows = conn.execute(
                """SELECT action_id, episode_id, revision, symbol, direction, expires_ms
                   FROM pending_user_actions
                   WHERE status='PENDING_USER_ACTION' AND expires_ms <= ?""",
                (now_ms,),
            ).fetchall()
            for r in rows:
                conn.execute(
                    """UPDATE pending_user_actions
                       SET status='MANUAL_REVIEW', updated_ms=?
                       WHERE action_id=?""",
                    (now_ms, r[0]),
                )
                moved.append(
                    {
                        "action_id": r[0],
                        "episode_id": r[1],
                        "revision": r[2],
                        "symbol": r[3],
                        "direction": r[4],
                        "expires_ms": r[5],
                        "status": "MANUAL_REVIEW",
                    }
                )
        return moved

    def record_execution_lift(
        self,
        lift: ExecutionLiftResult,
        *,
        symbol: str,
        notional_usdt: Decimal,
        recorded_ms: int,
        episode_id: str | None = None,
        db: sqlite3.Connection | None = None,
    ) -> None:
        bps: str | None = None
        if notional_usdt > Decimal("0"):
            bps = amount(lift.execution_lift_usdt / notional_usdt * Decimal("10000"))
        with self._tx(db) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO execution_lift_records (
                     pair_id, symbol, episode_id, recorded_ms,
                     observed_net_pnl_usdt, shadow_net_pnl_usdt, execution_lift_usdt,
                     notional_usdt, observed_minus_shadow_bps,
                     delta_gross_price_pnl_usdt, delta_fees_usdt, delta_funding_usdt,
                     adverse_selection_diagnostic_bps, double_count_guard_passed
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    lift.pair_id,
                    symbol,
                    episode_id,
                    recorded_ms,
                    amount(lift.observed_net_pnl_usdt),
                    amount(lift.shadow_net_pnl_usdt),
                    amount(lift.execution_lift_usdt),
                    amount(notional_usdt),
                    bps,
                    amount(lift.delta_gross_price_pnl_usdt),
                    amount(lift.delta_fees_usdt),
                    amount(lift.delta_funding_usdt),
                    amount(lift.adverse_selection_diagnostic_bps),
                    1 if lift.double_count_guard_passed else 0,
                ),
            )
