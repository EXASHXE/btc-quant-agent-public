#!/usr/bin/env python3
"""Transactional 23 -> 9 QUANT runtime SQLite domain consolidation, rehearsal, verification & rollback.

Consolidates active runtime SQLite stores into 9 production databases:
  - operator/ (4): market_evidence.sqlite, decision.sqlite, manual_trade_journal.sqlite,
                   bridge_outbox.sqlite (Delivery domain: outbox + ready + card_updates + summary + manifests)
  - radar/    (4): account_context.sqlite, prospective_scorecard.sqlite, guardian_ticks.sqlite,
                   radar_ops.sqlite (Radar Ops domain: candidate_events + runtime_telemetry + recurrence)
  - workspace/(1): workspace_state.sqlite (Workspace domain: client05_reviews_v3 + nonces + ingress +
                   guardian_incidents + opportunity_watchlist)

Safety & Integrity Guarantees:
  - Never mutates source directories during --mode rehearsal.
  - Uses SQLite Online Backup API (mode=ro) for consistent point-in-time snapshots.
  - Verifies PRAGMA integrity_check, PRAGMA foreign_key_check, application_id, user_version,
    row counts, primary-key sets, bidirectional EXCEPT diffs, indexes, triggers, and sqlite_sequence.
  - Reconciles legacy radar/opportunity_watchlist.sqlite before archival (fail-closed on unmigrated human rows).
  - Audits 23 -> 8 prospective_scorecard.sqlite merge feasibility (read-only) without weakening 23 -> 9 guarantees.
  - Supports deterministic rollback with post-cutover delta detection so new records are never silently dropped.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DELIVERY_APP_ID = 0x51424F58  # 'QBOX'
RADAR_OPS_APP_ID = 0x51524F50  # 'QROP'
WORKSPACE_APP_ID = 0x51575354  # 'QWST'


@dataclass(frozen=True, slots=True)
class SourceSpec:
    rel_path: str
    optional: bool = False
    tables_expected: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class DomainSpec:
    name: str
    target_rel_path: str
    app_id: int
    user_version: int
    sources: tuple[SourceSpec, ...]


DOMAINS: tuple[DomainSpec, ...] = (
    DomainSpec(
        name="delivery",
        target_rel_path="operator/bridge_outbox.sqlite",
        app_id=DELIVERY_APP_ID,
        user_version=1,
        sources=(
            SourceSpec("operator/bridge_outbox.sqlite", optional=False),
            SourceSpec("operator/bridge_outbox_ready.sqlite", optional=True),
            SourceSpec("operator/bridge_card_updates.sqlite", optional=True),
            SourceSpec("operator/bridge_summary_deliveries.sqlite", optional=True),
            SourceSpec("operator/advisory_v3_publications.sqlite", optional=True),
        ),
    ),
    DomainSpec(
        name="radar_ops",
        target_rel_path="radar/radar_ops.sqlite",
        app_id=RADAR_OPS_APP_ID,
        user_version=1,
        sources=(
            SourceSpec("radar/candidate_events.sqlite", optional=True),
            SourceSpec("radar/runtime_telemetry.sqlite", optional=True),
            SourceSpec("radar/recurrence.sqlite", optional=True),
        ),
    ),
    DomainSpec(
        name="workspace_state",
        target_rel_path="workspace/workspace_state.sqlite",
        app_id=WORKSPACE_APP_ID,
        user_version=1,
        sources=(
            SourceSpec("workspace/client05_reviews_v3.sqlite", optional=True),
            SourceSpec("workspace/feishu_gateway_nonces.sqlite", optional=True),
            SourceSpec("workspace/feishu_ingress.sqlite", optional=True),
            SourceSpec("workspace/guardian_incidents.sqlite", optional=True),
            SourceSpec("workspace/opportunity_watchlist.sqlite", optional=True),
        ),
    ),
)

UNTOUCHED_DBS: tuple[str, ...] = (
    "operator/market_evidence.sqlite",
    "operator/decision.sqlite",
    "operator/manual_trade_journal.sqlite",
    "radar/account_context.sqlite",
    "radar/prospective_scorecard.sqlite",
    "radar/guardian_ticks.sqlite",
)

RETIRED_FILES: tuple[str, ...] = (
    "radar/analysis.sqlite",
    "radar/bridge_outbox.sqlite",
    "radar/bridge_outbox_ready.sqlite",
    "radar/opportunity_watchlist.sqlite",
)


class ConsolidationError(RuntimeError):
    """Fail-closed consolidation error."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def check_no_sidecars(path: Path) -> list[str]:
    return [
        suffix
        for suffix in ("-wal", "-shm", "-journal")
        if os.path.lexists(str(path) + suffix)
    ]


def open_ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
    con.execute("PRAGMA query_only=ON")
    con.execute("PRAGMA trusted_schema=OFF")
    return con


def backup_sqlite_readonly(src: Path, dst: Path) -> dict[str, Any]:
    """Take a consistent point-in-time SQLite snapshot using the Online Backup API."""
    dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = dst.with_name(dst.name + ".tmp")
    if tmp.exists():
        tmp.unlink()
    with closing(open_ro(src)) as src_con, closing(sqlite3.connect(tmp)) as dst_con:
        src_con.backup(dst_con)
        dst_con.execute("PRAGMA journal_mode=DELETE")
        dst_con.execute("PRAGMA synchronous=FULL")
        integrity = dst_con.execute("PRAGMA integrity_check").fetchall()
        if integrity != [("ok",)]:
            raise ConsolidationError(f"SNAPSHOT_INTEGRITY_FAILED:{src}:{integrity}")
    os.chmod(tmp, 0o600)
    os.replace(tmp, dst)
    return {
        "source": str(src),
        "snapshot": str(dst),
        "size_bytes": dst.stat().st_size,
        "sha256": sha256_file(dst),
    }


def inspect_schema_objects(con: sqlite3.Connection) -> dict[str, Any]:
    rows = con.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_schema "
        "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()
    tables: dict[str, str] = {}
    indexes: dict[str, tuple[str, str]] = {}
    triggers: dict[str, tuple[str, str]] = {}
    views: dict[str, str] = {}
    for obj_type, name, tbl_name, sql in rows:
        if obj_type == "table":
            tables[name] = sql
        elif obj_type == "index" and sql:
            indexes[name] = (tbl_name, sql)
        elif obj_type == "trigger":
            triggers[name] = (tbl_name, sql)
        elif obj_type == "view":
            views[name] = sql
    has_seq = (
        con.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'").fetchone()
        is not None
    )
    fks: dict[str, list[tuple[Any, ...]]] = {}
    for tbl in tables:
        fk = con.execute(f'PRAGMA foreign_key_list("{tbl}")').fetchall()
        if fk:
            fks[tbl] = [tuple(r) for r in fk]
    return {
        "app_id": con.execute("PRAGMA application_id").fetchone()[0],
        "user_version": con.execute("PRAGMA user_version").fetchone()[0],
        "journal_mode": con.execute("PRAGMA journal_mode").fetchone()[0],
        "tables": tables,
        "indexes": indexes,
        "triggers": triggers,
        "views": views,
        "has_sqlite_sequence": has_seq,
        "foreign_keys": fks,
    }


def _table_columns(con: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in con.execute(f'PRAGMA table_info("{table}")').fetchall()]


def _table_pk_columns(con: sqlite3.Connection, table: str) -> list[str]:
    rows = [r for r in con.execute(f'PRAGMA table_info("{table}")').fetchall() if r[5] > 0]
    rows.sort(key=lambda r: r[5])
    return [r[1] for r in rows]


def _order_tables_by_fk(tables: dict[str, str], fks: dict[str, list[tuple[Any, ...]]]) -> list[str]:
    deps: dict[str, set[str]] = {t: set() for t in tables}
    for tbl, fk_list in fks.items():
        for fk in fk_list:
            ref_table = fk[2]
            if ref_table in tables and ref_table != tbl:
                deps[tbl].add(ref_table)
    ordered: list[str] = []
    remaining = set(tables)
    while remaining:
        ready = sorted(t for t in remaining if not (deps[t] & remaining))
        if not ready:
            raise ConsolidationError(f"FK_CYCLE_DETECTED:{sorted(remaining)}")
        ordered.extend(ready)
        remaining.difference_update(ready)
    return ordered


def reconcile_legacy_radar_watchlist(root: Path) -> dict[str, Any]:
    """Verify legacy radar/opportunity_watchlist.sqlite contains zero unmigrated human attention state."""
    legacy_path = root / "radar/opportunity_watchlist.sqlite"
    if not legacy_path.is_file():
        return {"present": False, "status": "ABSENT"}
    with closing(open_ro(legacy_path)) as con:
        info = inspect_schema_objects(con)
        counts = {}
        for tbl in sorted(info["tables"]):
            counts[tbl] = con.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0]
    human_tables = ("watchlist", "watchlist_history", "watchlist_requests", "watchlist_attention_undo_v1")
    unmigrated = {t: counts.get(t, 0) for t in human_tables if counts.get(t, 0) > 0}
    if unmigrated:
        raise ConsolidationError(
            f"LEGACY_RADAR_WATCHLIST_HAS_UNMIGRATED_HUMAN_STATE:{unmigrated}"
        )
    return {
        "present": True,
        "status": "SAFE_TO_ARCHIVE_ZERO_HUMAN_ROWS",
        "counts": counts,
        "opportunity_details_rows": counts.get("opportunity_details", 0),
    }


def audit_scorecard_merge_feasibility(root: Path) -> dict[str, Any]:
    """Read-only 23 -> 8 feasibility audit: prospective_scorecard.sqlite vs radar_ops sources."""
    scorecard_path = root / "radar/prospective_scorecard.sqlite"
    if not scorecard_path.is_file():
        return {"present": False, "verdict": "NOT_PRESENT"}
    with closing(open_ro(scorecard_path)) as sc:
        sc_info = inspect_schema_objects(sc)
        sc_counts = {
            t: sc.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            for t in sc_info["tables"]
        }
    ops_tables: set[str] = set()
    ops_indexes: set[str] = set()
    ops_triggers: set[str] = set()
    for rel in ("radar/candidate_events.sqlite", "radar/runtime_telemetry.sqlite", "radar/recurrence.sqlite"):
        p = root / rel
        if p.is_file():
            with closing(open_ro(p)) as con:
                info = inspect_schema_objects(con)
                ops_tables |= set(info["tables"])
                ops_indexes |= set(info["indexes"])
                ops_triggers |= set(info["triggers"])
    table_conflicts = sorted(set(sc_info["tables"]) & ops_tables)
    index_conflicts = sorted(set(sc_info["indexes"]) & ops_indexes)
    trigger_conflicts = sorted(set(sc_info["triggers"]) & ops_triggers)
    return {
        "present": True,
        "schema_conflicts": {
            "tables": table_conflicts,
            "indexes": index_conflicts,
            "triggers": trigger_conflicts,
        },
        "zero_schema_conflict": not (table_conflicts or index_conflicts or trigger_conflicts),
        "scorecard_counts": sc_counts,
        "scorecard_triggers": sorted(sc_info["triggers"]),
        "scorecard_has_immutability_triggers": bool(
            {"immutable_signal", "complete_once", "retain_signal"} <= set(sc_info["triggers"])
        ),
        "recommendation": (
            "DEFER_KEEP_SEPARATE_FOR_R5_9DB: zero schema conflicts, but prospective_scorecard holds "
            "long-horizon immutable evaluation evidence with independent read-only projection access; "
            "keeping 9 DBs preserves strict lifecycle/backup isolation while allowing future 8-DB merge if desired."
        ),
    }


def merge_domain(domain: DomainSpec, *, snapshot_root: Path, target_path: Path) -> dict[str, Any]:
    """Atomically build one consolidated domain SQLite DB from verified snapshot sources."""
    present_sources: list[tuple[SourceSpec, Path, dict[str, Any]]] = []
    seen_tables: dict[str, str] = {}
    seen_indexes: dict[str, str] = {}
    seen_triggers: dict[str, str] = {}
    seen_views: dict[str, str] = {}

    for src in domain.sources:
        src_path = snapshot_root / src.rel_path
        if not src_path.is_file():
            if not src.optional:
                raise ConsolidationError(f"REQUIRED_SOURCE_MISSING:{src.rel_path}")
            continue
        with closing(open_ro(src_path)) as con:
            info = inspect_schema_objects(con)
        if info["views"]:
            for v in info["views"]:
                if v in seen_views:
                    raise ConsolidationError(f"VIEW_COLLISION:{domain.name}:{v}")
                seen_views[v] = src.rel_path
        for t in info["tables"]:
            if t in seen_tables:
                raise ConsolidationError(f"TABLE_COLLISION:{domain.name}:{t}:{seen_tables[t]} vs {src.rel_path}")
            seen_tables[t] = src.rel_path
        for idx in info["indexes"]:
            if idx in seen_indexes:
                raise ConsolidationError(f"INDEX_COLLISION:{domain.name}:{idx}:{seen_indexes[idx]} vs {src.rel_path}")
            seen_indexes[idx] = src.rel_path
        for trg in info["triggers"]:
            if trg in seen_triggers:
                raise ConsolidationError(f"TRIGGER_COLLISION:{domain.name}:{trg}:{seen_triggers[trg]} vs {src.rel_path}")
            seen_triggers[trg] = src.rel_path
        present_sources.append((src, src_path, info))

    target_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp_path = target_path.with_name(target_path.name + ".consolidating.tmp")
    if tmp_path.exists():
        tmp_path.unlink()

    merged_tables: dict[str, int] = {}
    merged_triggers: list[str] = []
    merged_indexes: list[str] = []
    sequence_tables: list[str] = []

    try:
        with closing(sqlite3.connect(tmp_path, isolation_level=None)) as dst:
            dst.execute("PRAGMA journal_mode=DELETE")
            dst.execute("PRAGMA synchronous=FULL")
            dst.execute("PRAGMA foreign_keys=ON")
            dst.execute("PRAGMA trusted_schema=OFF")
            dst.execute("BEGIN IMMEDIATE")

            all_triggers: list[tuple[str, str]] = []
            all_indexes: list[tuple[str, str]] = []

            for _src, src_path, info in present_sources:
                ordered_tables = _order_tables_by_fk(info["tables"], info["foreign_keys"])
                for tbl in ordered_tables:
                    dst.execute(info["tables"][tbl])
                all_indexes.extend(
                    (idx_name, sql) for idx_name, (_t, sql) in sorted(info["indexes"].items())
                )
                all_triggers.extend(
                    (trg_name, sql) for trg_name, (_t, sql) in sorted(info["triggers"].items())
                )
                # Copy rows from read-only snapshot connection inside the single atomic transaction
                # BEFORE creating append-only triggers so historical rows load cleanly.
                with closing(open_ro(src_path)) as s_con:
                    for tbl in ordered_tables:
                        cols = _table_columns(dst, tbl)
                        col_list = ", ".join(f'"{c}"' for c in cols)
                        placeholders = ", ".join("?" for _ in cols)
                        rows = s_con.execute(f'SELECT {col_list} FROM "{tbl}"').fetchall()
                        if rows:
                            dst.executemany(
                                f'INSERT INTO main."{tbl}" ({col_list}) VALUES ({placeholders})',
                                rows,
                            )
                        cnt = dst.execute(f'SELECT COUNT(*) FROM main."{tbl}"').fetchone()[0]
                        merged_tables[tbl] = cnt
                    if info["has_sqlite_sequence"]:
                        seq_rows = s_con.execute("SELECT name, seq FROM sqlite_sequence").fetchall()
                        for s_name, s_val in seq_rows:
                            dst.execute(
                                "INSERT OR REPLACE INTO main.sqlite_sequence(name, seq) VALUES (?, ?)",
                                (s_name, s_val),
                            )
                            sequence_tables.append(s_name)

            for idx_name, sql in all_indexes:
                dst.execute(sql)
                merged_indexes.append(idx_name)
            for trg_name, sql in all_triggers:
                dst.execute(sql)
                merged_triggers.append(trg_name)

            dst.execute(f"PRAGMA application_id={domain.app_id}")
            dst.execute(f"PRAGMA user_version={domain.user_version}")
            dst.execute("COMMIT")

            fk_errors = dst.execute("PRAGMA foreign_key_check").fetchall()
            if fk_errors:
                raise ConsolidationError(f"FK_CHECK_FAILED:{domain.name}:{fk_errors}")
            integrity = dst.execute("PRAGMA integrity_check").fetchall()
            if integrity != [("ok",)]:
                raise ConsolidationError(f"INTEGRITY_CHECK_FAILED:{domain.name}:{integrity}")

        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise

    return {
        "domain": domain.name,
        "target": str(target_path),
        "target_sha256": sha256_file(target_path),
        "app_id": hex(domain.app_id),
        "user_version": domain.user_version,
        "sources_merged": [s.rel_path for s, _, _ in present_sources],
        "table_counts": merged_tables,
        "indexes": sorted(merged_indexes),
        "triggers": sorted(merged_triggers),
        "sequence_tables": sorted(sequence_tables),
    }


def verify_domain(domain: DomainSpec, *, snapshot_root: Path, target_root: Path) -> dict[str, Any]:
    """Prove byte-level logical equivalence between snapshot sources and consolidated domain DB."""
    target_path = target_root / domain.target_rel_path
    if not target_path.is_file():
        raise ConsolidationError(f"TARGET_DB_MISSING:{target_path}")
    sidecars = check_no_sidecars(target_path)
    if sidecars:
        raise ConsolidationError(f"TARGET_DB_HAS_SIDECARS:{target_path}:{sidecars}")
    mode = stat.S_IMODE(target_path.stat().st_mode)
    if mode != 0o600:
        raise ConsolidationError(f"TARGET_DB_PERMISSIONS:{target_path}:{oct(mode)}")

    table_proofs: dict[str, Any] = {}
    trigger_proofs: dict[str, bool] = {}
    index_proofs: dict[str, bool] = {}

    with closing(open_ro(target_path)) as dst:
        integrity = dst.execute("PRAGMA integrity_check").fetchall()
        if integrity != [("ok",)]:
            raise ConsolidationError(f"VERIFY_INTEGRITY_FAILED:{target_path}:{integrity}")
        fk_errors = dst.execute("PRAGMA foreign_key_check").fetchall()
        if fk_errors:
            raise ConsolidationError(f"VERIFY_FK_FAILED:{target_path}:{fk_errors}")
        dst_info = inspect_schema_objects(dst)
        if dst_info["app_id"] != domain.app_id or dst_info["user_version"] != domain.user_version:
            raise ConsolidationError(
                f"VERIFY_IDENTITY_MISMATCH:{domain.name}:"
                f"got=({hex(dst_info['app_id'])},{dst_info['user_version']}) "
                f"expected=({hex(domain.app_id)},{domain.user_version})"
            )

        for src in domain.sources:
            src_path = snapshot_root / src.rel_path
            if not src_path.is_file():
                continue
            with closing(open_ro(src_path)) as s_con:
                src_info = inspect_schema_objects(s_con)
            for idx_name in src_info["indexes"]:
                ok = idx_name in dst_info["indexes"]
                index_proofs[idx_name] = ok
                if not ok:
                    raise ConsolidationError(f"VERIFY_INDEX_MISSING:{domain.name}:{idx_name}")
            for trg_name, (_tbl, trg_sql) in src_info["triggers"].items():
                ok = trg_name in dst_info["triggers"] and dst_info["triggers"][trg_name][1] == trg_sql
                trigger_proofs[trg_name] = ok
                if not ok:
                    raise ConsolidationError(f"VERIFY_TRIGGER_MISMATCH:{domain.name}:{trg_name}")

            dst.execute("ATTACH DATABASE ? AS srcdb", (src_path.resolve().as_uri() + "?mode=ro",))
            try:
                for tbl in sorted(src_info["tables"]):
                    cols = _table_columns(dst, tbl)
                    col_list = ", ".join(f'"{c}"' for c in cols)
                    src_cnt = dst.execute(f'SELECT COUNT(*) FROM srcdb."{tbl}"').fetchone()[0]
                    dst_cnt = dst.execute(f'SELECT COUNT(*) FROM main."{tbl}"').fetchone()[0]
                    src_minus_dst = dst.execute(
                        f'SELECT COUNT(*) FROM (SELECT {col_list} FROM srcdb."{tbl}" '
                        f'EXCEPT SELECT {col_list} FROM main."{tbl}")'
                    ).fetchone()[0]
                    dst_minus_src = dst.execute(
                        f'SELECT COUNT(*) FROM (SELECT {col_list} FROM main."{tbl}" '
                        f'EXCEPT SELECT {col_list} FROM srcdb."{tbl}")'
                    ).fetchone()[0]
                    pks = _table_pk_columns(dst, tbl)
                    pk_diff = 0
                    if pks:
                        pk_list = ", ".join(f'"{c}"' for c in pks)
                        pk_a = dst.execute(
                            f'SELECT COUNT(*) FROM (SELECT {pk_list} FROM srcdb."{tbl}" '
                            f'EXCEPT SELECT {pk_list} FROM main."{tbl}")'
                        ).fetchone()[0]
                        pk_b = dst.execute(
                            f'SELECT COUNT(*) FROM (SELECT {pk_list} FROM main."{tbl}" '
                            f'EXCEPT SELECT {pk_list} FROM srcdb."{tbl}")'
                        ).fetchone()[0]
                        pk_diff = pk_a + pk_b
                    if src_cnt != dst_cnt or src_minus_dst != 0 or dst_minus_src != 0 or pk_diff != 0:
                        raise ConsolidationError(
                            f"VERIFY_DATA_MISMATCH:{domain.name}:{tbl}:"
                            f"src={src_cnt} dst={dst_cnt} s-d={src_minus_dst} d-s={dst_minus_src} pk={pk_diff}"
                        )
                    table_proofs[tbl] = {
                        "source": src.rel_path,
                        "rows": dst_cnt,
                        "src_minus_dst": src_minus_dst,
                        "dst_minus_src": dst_minus_src,
                        "pk_diff": pk_diff,
                        "status": "PASS",
                    }
                if src_info["has_sqlite_sequence"]:
                    seq_diff = dst.execute(
                        "SELECT COUNT(*) FROM ("
                        "SELECT name, seq FROM srcdb.sqlite_sequence EXCEPT SELECT name, seq FROM main.sqlite_sequence"
                        ")"
                    ).fetchone()[0]
                    if seq_diff != 0:
                        raise ConsolidationError(f"VERIFY_SEQUENCE_MISMATCH:{domain.name}:{src.rel_path}")
            finally:
                dst.execute("DETACH DATABASE srcdb")

    return {
        "domain": domain.name,
        "status": "PASS",
        "integrity_check": "ok",
        "foreign_key_check": "ok",
        "permissions": "0o600",
        "sidecars": [],
        "tables_verified": len(table_proofs),
        "indexes_verified": len(index_proofs),
        "triggers_verified": len(trigger_proofs),
        "table_proofs": table_proofs,
    }


def detect_post_cutover_deltas(root: Path, backup_dir: Path) -> dict[str, Any]:
    """Compare current consolidated DBs against pre-cutover snapshot backups to catch new rows."""
    deltas: dict[str, Any] = {}
    for domain in DOMAINS:
        target_path = root / domain.target_rel_path
        if not target_path.is_file():
            continue
        with closing(open_ro(target_path)) as dst:
            dst_info = inspect_schema_objects(dst)
            for src in domain.sources:
                bak_path = backup_dir / src.rel_path
                if not bak_path.is_file():
                    continue
                with closing(open_ro(bak_path)) as s_con:
                    src_info = inspect_schema_objects(s_con)
                dst.execute("ATTACH DATABASE ? AS bakdb", (bak_path.resolve().as_uri() + "?mode=ro",))
                try:
                    for tbl in sorted(src_info["tables"]):
                        if tbl not in dst_info["tables"]:
                            continue
                        cols = _table_columns(dst, tbl)
                        col_list = ", ".join(f'"{c}"' for c in cols)
                        added_rows = dst.execute(
                            f'SELECT {col_list} FROM main."{tbl}" '
                            f'EXCEPT SELECT {col_list} FROM bakdb."{tbl}"'
                        ).fetchall()
                        removed_rows = dst.execute(
                            f'SELECT {col_list} FROM bakdb."{tbl}" '
                            f'EXCEPT SELECT {col_list} FROM main."{tbl}"'
                        ).fetchall()
                        if added_rows or removed_rows:
                            deltas[f"{domain.name}.{tbl}"] = {
                                "added_count": len(added_rows),
                                "removed_count": len(removed_rows),
                                "columns": cols,
                                "added_sample": [list(r) for r in added_rows[:50]],
                            }
                finally:
                    dst.execute("DETACH DATABASE bakdb")
    return deltas


def run_apply(
    *,
    root: Path,
    backup_dir: Path,
    archive_stamp: str,
    confirm_live_quiesced: bool = False,
) -> dict[str, Any]:
    """Execute transactional 23 -> 9 consolidation against root (requires quiesced services)."""
    if root.resolve() == Path("/var/lib/quant") and not confirm_live_quiesced:
        raise ConsolidationError("LIVE_ROOT_REQUIRES_EXPLICIT_QUIESCED_CONFIRMATION")

    # Fail closed if any active DB has live SQLite sidecars.
    for domain in DOMAINS:
        for src in domain.sources:
            p = root / src.rel_path
            if p.is_file():
                sc = check_no_sidecars(p)
                if sc:
                    raise ConsolidationError(f"ACTIVE_SIDECARS_PRESENT:{p}:{sc}")

    watchlist_audit = reconcile_legacy_radar_watchlist(root)

    # 1. Consistent backup of all source and retired files.
    backup_manifest: dict[str, Any] = {
        "created_utc": datetime.now(UTC).isoformat(),
        "root": str(root),
        "archive_stamp": archive_stamp,
        "backups": {},
    }
    all_to_backup = [
        src.rel_path for d in DOMAINS for src in d.sources
    ] + list(RETIRED_FILES)
    for rel in dict.fromkeys(all_to_backup):
        p = root / rel
        if p.is_file():
            backup_manifest["backups"][rel] = backup_sqlite_readonly(p, backup_dir / rel)

    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    (backup_dir / "manifest.json").write_text(
        json.dumps(backup_manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    # 2. Merge into target domain DBs from consistent backups.
    merge_results = []
    verify_results = []
    for domain in DOMAINS:
        target = root / domain.target_rel_path
        merge_results.append(merge_domain(domain, snapshot_root=backup_dir, target_path=target))
        verify_results.append(verify_domain(domain, snapshot_root=backup_dir, target_root=root))

    # 3. Archive replaced legacy source files + retired files (never delete).
    archive_dir = root / "archive" / f"data-consolidation-{archive_stamp}"
    archived: list[str] = []
    target_rels = {d.target_rel_path for d in DOMAINS}
    to_archive = [
        rel for rel in backup_manifest["backups"] if rel not in target_rels
    ]
    for rel in to_archive:
        src_p = root / rel
        if src_p.is_file():
            dst_p = archive_dir / rel
            dst_p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.move(str(src_p), str(dst_p))
            os.chmod(dst_p, 0o600)
            archived.append(rel)

    active_dbs = sorted(
        str(p.relative_to(root))
        for sub in ("operator", "radar", "workspace")
        if (root / sub).is_dir()
        for p in (root / sub).glob("*.sqlite")
        if not p.name.startswith("archived-evidence-")
    )
    return {
        "mode": "apply",
        "root": str(root),
        "backup_dir": str(backup_dir),
        "archive_dir": str(archive_dir),
        "watchlist_reconciliation": watchlist_audit,
        "merges": merge_results,
        "verifications": verify_results,
        "archived_files": archived,
        "active_non_archive_dbs": active_dbs,
        "active_db_count": len(active_dbs),
    }


def run_rollback(
    *,
    root: Path,
    backup_dir: Path,
    allow_post_cutover_delta: bool = False,
) -> dict[str, Any]:
    """Restore pre-cutover legacy SQLite files with post-cutover delta protection."""
    manifest_path = backup_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ConsolidationError(f"ROLLBACK_MANIFEST_MISSING:{manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ConsolidationError("ROLLBACK_MANIFEST_EMPTY") from exc
    backups = manifest.get("backups") if isinstance(manifest, dict) else None
    if not isinstance(backups, dict) or not backups:
        raise ConsolidationError("ROLLBACK_MANIFEST_EMPTY")
    resolved_root = root.resolve()
    for rel, meta in backups.items():
        path = Path(rel)
        if (
            not isinstance(meta, dict)
            or not path.parts
            or path.anchor
            or ".." in path.parts
            or path.as_posix() != rel
            or "\\" in rel
            or "\0" in rel
            or not (root / path).parent.resolve().is_relative_to(resolved_root)
        ):
            raise ConsolidationError("ROLLBACK_MANIFEST_EMPTY")

    # Preflight every target and backup before opening the live DBs for delta detection.
    backed_up_rels = set(backups)
    domain_rels = {domain.target_rel_path for domain in DOMAINS}
    for rel in sorted(backed_up_rels | domain_rels):
        p = root / rel
        sc = check_no_sidecars(p)
        if sc:
            raise ConsolidationError(f"ROLLBACK_ACTIVE_SIDECARS_PRESENT:{p}:{sc}")

    backup_entries = sorted(backups.items())
    for rel, meta in backup_entries:
        bak_file = backup_dir / rel
        if not bak_file.is_file():
            raise ConsolidationError(f"ROLLBACK_BACKUP_MISSING:{rel}")
        expected_sha = meta.get("sha256")
        if not isinstance(expected_sha, str) or not expected_sha or sha256_file(bak_file) != expected_sha:
            raise ConsolidationError(f"ROLLBACK_SHA256_MISMATCH:{rel}")
        try:
            with closing(open_ro(bak_file)) as con:
                integrity = con.execute("PRAGMA integrity_check").fetchall()
        except sqlite3.DatabaseError as exc:
            raise ConsolidationError(f"ROLLBACK_BACKUP_INTEGRITY_FAILED:{rel}:{exc}") from exc
        if integrity != [("ok",)]:
            raise ConsolidationError(f"ROLLBACK_BACKUP_INTEGRITY_FAILED:{rel}:{integrity}")

    deltas = detect_post_cutover_deltas(root, backup_dir)
    delta_report_path = None
    if deltas:
        delta_report_path = backup_dir / "post_cutover_delta.json"
        delta_report_path.write_text(
            json.dumps(deltas, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        if not allow_post_cutover_delta:
            raise ConsolidationError(
                f"ROLLBACK_BLOCKED_POST_CUTOVER_DELTA:{sorted(deltas)} "
                f"(exported to {delta_report_path}; re-run with --allow-post-cutover-delta to proceed)"
            )

    # Stage and verify every copy before committing any replacements.
    staged: list[tuple[Path, Path, str]] = []
    restored: list[str] = []
    try:
        for rel, meta in backup_entries:
            bak_file = backup_dir / rel
            dst_file = root / rel
            dst_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = dst_file.with_name(dst_file.name + ".rollback.tmp")
            tmp.touch(mode=0o600, exist_ok=False)
            staged.append((tmp, dst_file, rel))
            shutil.copyfile(bak_file, tmp)
            os.chmod(tmp, 0o600)
            if sha256_file(tmp) != meta["sha256"]:
                raise ConsolidationError(f"ROLLBACK_SHA256_MISMATCH:{rel}")

        for tmp, dst_file, rel in staged:
            os.replace(tmp, dst_file)
            restored.append(rel)
    finally:
        for tmp, _, _ in staged:
            tmp.unlink(missing_ok=True)

    # Remove newly introduced consolidated DBs only after all replacements succeed.
    removed_new_domains: list[str] = []
    for domain in DOMAINS:
        if domain.target_rel_path not in backed_up_rels:
            p = root / domain.target_rel_path
            if p.is_file():
                p.unlink()
                removed_new_domains.append(domain.target_rel_path)

    return {
        "mode": "rollback",
        "root": str(root),
        "backup_dir": str(backup_dir),
        "post_cutover_deltas": deltas,
        "delta_report_path": str(delta_report_path) if delta_report_path else None,
        "removed_new_domains": removed_new_domains,
        "restored_files": restored,
        "preflight_verified_backups": sorted(backed_up_rels),
    }


def run_rehearsal(*, live_root: Path, staging_dir: Path) -> dict[str, Any]:
    """Pure read-only staging rehearsal against live_root (zero mutations to live_root)."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    staging_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    snapshot_root = staging_dir / "snapshot"
    staged_root = staging_dir / "staged"
    backup_dir = staging_dir / "backup"
    rollback_test_root = staging_dir / "rollback_test"

    # Snapshot all active + legacy + retired DBs using read-only Online Backup API.
    # For very large untouched DBs (market_evidence 1.5GB, decision 282MB), record read-only
    # metadata/integrity status without copying gigabytes; copy small untouched DBs + all merged/retired DBs.
    snapshot_records: dict[str, Any] = {}
    all_target_rels = [
        *(src.rel_path for d in DOMAINS for src in d.sources),
        *RETIRED_FILES,
        "operator/manual_trade_journal.sqlite",
        "radar/account_context.sqlite",
        "radar/prospective_scorecard.sqlite",
        "radar/guardian_ticks.sqlite",
    ]
    for rel in dict.fromkeys(all_target_rels):
        src = live_root / rel
        if src.is_file():
            snapshot_records[rel] = backup_sqlite_readonly(src, snapshot_root / rel)

    large_untouched_audit: dict[str, Any] = {}
    for rel in ("operator/market_evidence.sqlite", "operator/decision.sqlite"):
        src = live_root / rel
        if src.is_file():
            with closing(open_ro(src)) as con:
                large_untouched_audit[rel] = {
                    "size_bytes": src.stat().st_size,
                    "app_id": hex(con.execute("PRAGMA application_id").fetchone()[0]),
                    "user_version": con.execute("PRAGMA user_version").fetchone()[0],
                    "journal_mode": con.execute("PRAGMA journal_mode").fetchone()[0],
                    "sidecars": check_no_sidecars(src),
                }

    # Copy snapshot into staged_root to simulate full apply.
    shutil.copytree(snapshot_root, staged_root, dirs_exist_ok=True)
    # Create placeholder untouched markers for the 2 large untouched DBs only for active count accounting.
    apply_report = run_apply(
        root=staged_root,
        backup_dir=backup_dir,
        archive_stamp=stamp,
        confirm_live_quiesced=True,
    )

    # Verify rollback roundtrip on an independent copy of staged_root.
    shutil.copytree(staged_root, rollback_test_root, dirs_exist_ok=True)
    rollback_report = run_rollback(
        root=rollback_test_root,
        backup_dir=backup_dir,
        allow_post_cutover_delta=False,
    )

    # Verify rollback_test_root restored files match snapshot_root hashes byte-for-byte.
    rollback_hash_verified = True
    for rel, meta in snapshot_records.items():
        if rel in rollback_report["restored_files"] and sha256_file(rollback_test_root / rel) != meta["sha256"]:
            rollback_hash_verified = False
            raise ConsolidationError(f"REHEARSAL_ROLLBACK_HASH_MISMATCH:{rel}")

    scorecard_audit = audit_scorecard_merge_feasibility(snapshot_root)

    report = {
        "schema": "QUANT_DATA_CONSOLIDATION_REHEARSAL_V1",
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "live_root": str(live_root),
        "staging_dir": str(staging_dir),
        "live_root_mutated": False,
        "snapshot_count": len(snapshot_records),
        "snapshots": snapshot_records,
        "large_untouched_readonly_audit": large_untouched_audit,
        "apply_rehearsal": apply_report,
        "projected_production_active_db_count": apply_report["active_db_count"] + len(large_untouched_audit),
        "rollback_roundtrip": rollback_report | {"byte_for_byte_hash_verified": rollback_hash_verified},
        "scorecard_23_to_8_feasibility": scorecard_audit,
        "overall_status": "PASS",
    }
    report_path = staging_dir / "REHEARSAL_REPORT.json"
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="QUANT 23 -> 9 SQLite Data Domain Consolidation Tool")
    parser.add_argument("--mode", choices=("rehearsal", "apply", "verify", "rollback"), required=True)
    parser.add_argument("--live-root", type=Path, default=Path("/var/lib/quant"))
    parser.add_argument("--root", type=Path)
    parser.add_argument("--staging-dir", type=Path)
    parser.add_argument("--backup-dir", type=Path)
    parser.add_argument("--confirm-live-quiesced", action="store_true")
    parser.add_argument("--allow-post-cutover-delta", action="store_true")
    args = parser.parse_args(argv)

    try:
        if args.mode == "rehearsal":
            if args.staging_dir is None:
                raise ConsolidationError("--staging-dir is required for --mode rehearsal")
            result = run_rehearsal(live_root=args.live_root, staging_dir=args.staging_dir)
        elif args.mode == "apply":
            if args.root is None or args.backup_dir is None:
                raise ConsolidationError("--root and --backup-dir are required for --mode apply")
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            result = run_apply(
                root=args.root,
                backup_dir=args.backup_dir,
                archive_stamp=stamp,
                confirm_live_quiesced=args.confirm_live_quiesced,
            )
        elif args.mode == "verify":
            if args.root is None or args.backup_dir is None:
                raise ConsolidationError("--root and --backup-dir are required for --mode verify")
            result = {
                "mode": "verify",
                "verifications": [
                    verify_domain(d, snapshot_root=args.backup_dir, target_root=args.root)
                    for d in DOMAINS
                ],
                "overall_status": "PASS",
            }
        else:
            if args.root is None or args.backup_dir is None:
                raise ConsolidationError("--root and --backup-dir are required for --mode rollback")
            result = run_rollback(
                root=args.root,
                backup_dir=args.backup_dir,
                allow_post_cutover_delta=args.allow_post_cutover_delta,
            )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except ConsolidationError as exc:
        print(json.dumps({"overall_status": "FAIL", "error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
