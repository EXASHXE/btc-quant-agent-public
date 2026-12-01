"""Separate versioned append-only SQLite Journal V2 for S9 shadow & V2 strategies.

S9-C guarantees:
- Distinct APP_ID (0x51533932), user_version=2, and exact DDL completely separate
  from legacy B2 decision.sqlite (B2_APP_ID=0x51423244, user_version=1).
- Private directory/file path enforcement with zero operator journal aliases.
- Append-only cards, episodes, and hash-chained events locked by SQLite triggers
  and authorizer, with atomic transactions (PRAGMA synchronous=FULL, DELETE journal).
- Strategy/version/spec/code/mode/symbol/as-of/evidence pinned in identity & rows.
- Zero collisions when multiple strategies evaluate the same (symbol, as_of_ms).
- Rejects corruption, incompatible duplicates, backdated writes, future evidence,
  wrong observation mode, illegal episode transitions, drain-created new episodes,
  replay mismatches, and unavailable historical replay code (REPLAY_VERSION_UNAVAILABLE).
"""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any

from .strategy_catalog import DEFAULT_STRATEGY_CATALOG, StrategyCatalog
from .strategy_contracts import (
    ACCOUNT_UNAVAILABLE,
    ACTIVE_EPISODE_STATES,
    EPISODE_DOMAIN_DISCLAIMER,
    EPISODE_STATES,
    JOURNAL_LANES,
    MARKET_STATUSES,
    OBSERVATION_MODES,
    StrategyContractError,
    StrategyEvaluationInput,
    StrategyEvaluationOutput,
    StrategyIdentity,
    StrategySpec,
    canonical_encode,
    canonical_sha256,
    require_exact_int,
    require_sha256,
    require_symbol,
)
from .strategy_selection import (
    SelectionError,
    build_recovery_identity,
    cycle_boundary_from_dict,
    recovery_identity_from_dict,
)

JOURNAL_V2_APP_ID = 0x51533932  # 'QS92'
JOURNAL_V2_USER_VERSION = 2
JOURNAL_V2_SCHEMA_VERSION = "QUANT_DECISION_JOURNAL_V2"
CARD_V2_SCHEMA = "QUANT_STRATEGY_CARD_V2"
EPISODE_V2_SCHEMA = "QUANT_STRATEGY_EPISODE_V2"

FORBIDDEN_FILENAMES: frozenset[str] = frozenset(
    {
        "decision.sqlite",
        "market_evidence.sqlite",
        "bridge_outbox.sqlite",
        "recurrence.sqlite",
    }
)
OPERATOR_DIR_MARKERS: tuple[str, ...] = ("decision.sqlite", "market_evidence.sqlite")
FORBIDDEN_PATH_COMPONENTS: frozenset[str] = frozenset(
    {".quant-v080", ".quant-v080-venv", ".hermes", ".quant-research-data"}
)

V2_TRANSITIONS: Mapping[str, frozenset[str]] = {
    "CANDIDATE": frozenset({"CANDIDATE", "TRIGGERED", "EXECUTABLE", "INVALID", "EXPIRED"}),
    "TRIGGERED": frozenset({"TRIGGERED", "EXECUTABLE", "INVALID", "EXPIRED"}),
    "EXECUTABLE": frozenset({"EXECUTABLE", "TRIGGERED", "INVALID", "EXPIRED"}),
    "INVALID": frozenset({"INVALID"}),
    "EXPIRED": frozenset({"EXPIRED"}),
}

SCHEMA_V2: tuple[str, ...] = (
    """CREATE TABLE identity (
        schema_version TEXT NOT NULL,
        journal_lane TEXT NOT NULL CHECK(journal_lane IN ('ELIGIBLE','SHADOW')),
        strategy_id TEXT NOT NULL,
        strategy_version TEXT NOT NULL,
        spec_sha256 TEXT NOT NULL,
        parameters_sha256 TEXT NOT NULL,
        code_sha256 TEXT NOT NULL,
        dependency_sha256 TEXT NOT NULL,
        governance_ceiling TEXT NOT NULL,
        initial_observation_mode TEXT NOT NULL,
        spec_json TEXT NOT NULL,
        identity_sha256 TEXT NOT NULL
    )""",
    """CREATE TABLE episodes (
        id TEXT PRIMARY KEY,
        strategy_id TEXT NOT NULL,
        strategy_version TEXT NOT NULL,
        spec_sha256 TEXT NOT NULL,
        code_sha256 TEXT NOT NULL,
        observation_mode TEXT NOT NULL,
        symbol TEXT NOT NULL,
        group_id TEXT NOT NULL,
        opened_ms INTEGER NOT NULL,
        expires_at_ms INTEGER NOT NULL,
        immutable TEXT NOT NULL,
        payload_sha TEXT NOT NULL,
        UNIQUE(strategy_id, strategy_version, spec_sha256, symbol, group_id)
    )""",
    """CREATE TABLE cards (
        id TEXT PRIMARY KEY,
        strategy_id TEXT NOT NULL,
        strategy_version TEXT NOT NULL,
        spec_sha256 TEXT NOT NULL,
        code_sha256 TEXT NOT NULL,
        observation_mode TEXT NOT NULL,
        symbol TEXT NOT NULL,
        as_of INTEGER NOT NULL,
        bar_cutoff_ms INTEGER NOT NULL,
        evidence_lane TEXT NOT NULL,
        evidence_sha256 TEXT NOT NULL,
        generation_id TEXT NOT NULL,
        episode_id TEXT REFERENCES episodes(id),
        episode_state TEXT,
        market_status TEXT NOT NULL,
        payload TEXT NOT NULL,
        payload_sha TEXT NOT NULL,
        UNIQUE(strategy_id, strategy_version, spec_sha256, symbol, as_of)
    )""",
    "CREATE INDEX v2_episode_cards ON cards(episode_id, as_of DESC)",
    "CREATE INDEX v2_symbol_as_of ON cards(symbol, as_of DESC)",
    """CREATE TABLE events (
        seq INTEGER PRIMARY KEY,
        event_id TEXT NOT NULL UNIQUE,
        card_id TEXT NOT NULL REFERENCES cards(id),
        episode_id TEXT REFERENCES episodes(id),
        strategy_id TEXT NOT NULL,
        strategy_version TEXT NOT NULL,
        spec_sha256 TEXT NOT NULL,
        code_sha256 TEXT NOT NULL,
        observation_mode TEXT NOT NULL,
        kind TEXT NOT NULL,
        evidence_lane TEXT NOT NULL,
        payload TEXT NOT NULL,
        prior_sha TEXT,
        sha TEXT NOT NULL
    )""",
)

V2_TABLES: frozenset[str] = frozenset({"identity", "episodes", "cards", "events"})
V2_INDEXES: frozenset[str] = frozenset({"v2_episode_cards", "v2_symbol_as_of"})
V2_LOCKS: frozenset[str] = frozenset(
    f"lock_v2_{table}_{op}" for table in V2_TABLES for op in ("UPDATE", "DELETE")
)


class JournalV2Error(StrategyContractError):
    """Typed fail-closed error for Journal V2 schema, path, mode, integrity, or replay."""


def _require_v2(condition: object, code: str, detail: str = "") -> None:
    if not condition:
        raise JournalV2Error(code, detail)


def compute_v2_card_id(
    *,
    strategy_id: str,
    strategy_version: str,
    spec_sha256: str,
    code_sha256: str,
    observation_mode: str,
    symbol: str,
    as_of_ms: int,
    bar_cutoff_ms: int,
    evidence_lane: str,
    evidence_sha256: str,
    generation_id: str,
) -> str:
    return canonical_sha256(
        [
            CARD_V2_SCHEMA,
            strategy_id,
            strategy_version,
            spec_sha256,
            code_sha256,
            observation_mode,
            symbol,
            as_of_ms,
            bar_cutoff_ms,
            evidence_lane,
            evidence_sha256,
            generation_id,
        ]
    )


def compute_v2_episode_id(
    *,
    strategy_id: str,
    strategy_version: str,
    spec_sha256: str,
    code_sha256: str,
    observation_mode: str,
    symbol: str,
    group_id: str,
    opened_ms: int,
) -> str:
    return canonical_sha256(
        [
            EPISODE_V2_SCHEMA,
            strategy_id,
            strategy_version,
            spec_sha256,
            code_sha256,
            observation_mode,
            symbol,
            group_id,
            opened_ms,
        ]
    )


def _validate_private_journal_path(path: Path, *, create: bool) -> Path:
    _require_v2(isinstance(path, Path), "JOURNAL_V2_INVALID_PATH", "Path required")
    abs_path = Path(os.path.abspath(path))
    _require_v2(
        abs_path.name not in FORBIDDEN_FILENAMES and abs_path.name.endswith(".sqlite"),
        "JOURNAL_V2_FORBIDDEN_FILENAME",
        abs_path.name,
    )
    _require_v2(
        not FORBIDDEN_PATH_COMPONENTS.intersection(abs_path.parts),
        "JOURNAL_V2_PROTECTED_PATH_FORBIDDEN",
        str(abs_path),
    )

    parent = abs_path.parent
    if create:
        # Create missing subdirectories privately (0o700) without following symlinks.
        missing_parts: list[str] = []
        cursor = parent
        while not os.path.lexists(cursor):
            missing_parts.append(cursor.name)
            if cursor == cursor.parent:
                break
            cursor = cursor.parent
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open("/", flags)
        try:
            for part in cursor.parts[1:]:
                next_fd = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = next_fd
            for name in reversed(missing_parts):
                os.mkdir(name, 0o700, dir_fd=fd)
                next_fd = os.open(name, flags, dir_fd=fd)
                os.close(fd)
                fd = next_fd
            parent_st = os.fstat(fd)
            _require_v2(
                parent_st.st_uid == os.getuid() and (stat.S_IMODE(parent_st.st_mode) & 0o077) == 0,
                "JOURNAL_V2_DIR_PERMISSIONS",
                oct(stat.S_IMODE(parent_st.st_mode)),
            )
            for marker in OPERATOR_DIR_MARKERS:
                try:
                    os.stat(marker, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                raise JournalV2Error("JOURNAL_V2_OPERATOR_ALIAS_FORBIDDEN", marker)
        except JournalV2Error:
            raise
        except OSError as exc:
            raise JournalV2Error("JOURNAL_V2_DIR_ERROR", str(exc)) from exc
        finally:
            with suppress(OSError):
                os.close(fd)
    else:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open("/", flags)
        try:
            for part in parent.parts[1:]:
                next_fd = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = next_fd
            parent_st = os.fstat(fd)
            _require_v2(
                parent_st.st_uid == os.getuid() and (stat.S_IMODE(parent_st.st_mode) & 0o077) == 0,
                "JOURNAL_V2_DIR_PERMISSIONS",
                oct(stat.S_IMODE(parent_st.st_mode)),
            )
            for marker in OPERATOR_DIR_MARKERS:
                try:
                    os.stat(marker, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                raise JournalV2Error("JOURNAL_V2_OPERATOR_ALIAS_FORBIDDEN", marker)
        except JournalV2Error:
            raise
        except OSError as exc:
            raise JournalV2Error("JOURNAL_V2_DIR_ERROR", str(exc)) from exc
        finally:
            with suppress(OSError):
                os.close(fd)

    if os.path.lexists(abs_path):
        info = os.lstat(abs_path)
        _require_v2(
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == os.getuid()
            and (stat.S_IMODE(info.st_mode) & 0o077) == 0,
            "JOURNAL_V2_FILE_PERMISSIONS",
            f"{abs_path}: mode={oct(stat.S_IMODE(info.st_mode))}",
        )
    elif create:
        fd = os.open(
            abs_path,
            os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        os.close(fd)
    else:
        raise JournalV2Error("JOURNAL_V2_MISSING", str(abs_path))

    return abs_path


def strategy_journal_path(root: Path, identity: StrategyIdentity, *, lane: str) -> Path:
    """Compute canonical private V2 journal path isolated by lane and strategy/version/spec."""
    _require_v2(type(lane) is str and lane in JOURNAL_LANES, "JOURNAL_V2_INVALID_LANE", repr(lane))
    if lane == "SHADOW":
        _require_v2(identity.observation_mode != "ELIGIBLE", "JOURNAL_V2_MODE_VIOLATION")
        subdir = "shadow"
    else:
        _require_v2(identity.governance_ceiling == "ELIGIBLE_ALLOWED", "STRATEGY_CEILING_VIOLATION")
        _require_v2(identity.observation_mode != "SHADOW_OBSERVATION", "JOURNAL_V2_MODE_VIOLATION")
        subdir = "journals"
    return Path(os.path.abspath(root)) / subdir / f"{identity.journal_key}.sqlite"


def _v2_append_authorizer(
    action: int, table: str | None, column: str | None, database: str | None, source: str | None
) -> int:
    allowed = {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        sqlite3.SQLITE_TRANSACTION,
        sqlite3.SQLITE_PRAGMA,
    }
    if action in allowed and (action != sqlite3.SQLITE_PRAGMA or column is None):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_INSERT and database == "main" and table in {"episodes", "cards", "events"}:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _identity_record_sha256(record: Mapping[str, Any]) -> str:
    body = {k: record[k] for k in sorted(record) if k != "identity_sha256"}
    return canonical_sha256(body)


def _check_mode_allowed_for_lane(lane: str, governance_ceiling: str, observation_mode: str) -> None:
    _require_v2(observation_mode in OBSERVATION_MODES, "JOURNAL_V2_INVALID_MODE", repr(observation_mode))
    if governance_ceiling == "SHADOW_ONLY" and observation_mode == "ELIGIBLE":
        raise JournalV2Error("STRATEGY_CEILING_VIOLATION", "SHADOW_ONLY forbids ELIGIBLE")
    if lane == "SHADOW" and observation_mode == "ELIGIBLE":
        raise JournalV2Error("JOURNAL_V2_MODE_VIOLATION", "SHADOW journal forbids ELIGIBLE cards")
    if lane == "ELIGIBLE" and observation_mode == "SHADOW_OBSERVATION":
        raise JournalV2Error("JOURNAL_V2_MODE_VIOLATION", "ELIGIBLE journal forbids SHADOW_OBSERVATION cards")


def _verify_v2_schema_and_identity(db: sqlite3.Connection) -> dict[str, Any]:
    app_id = int(db.execute("PRAGMA application_id").fetchone()[0])
    user_version = int(db.execute("PRAGMA user_version").fetchone()[0])
    _require_v2(
        app_id == JOURNAL_V2_APP_ID and user_version == JOURNAL_V2_USER_VERSION,
        "JOURNAL_V2_WRONG_SCHEMA",
        f"app_id={app_id} user_version={user_version}",
    )
    rows = {
        row["name"]: row
        for row in db.execute(
            "SELECT type, name, sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    expected_objects = V2_TABLES | V2_INDEXES | V2_LOCKS
    _require_v2(set(rows.keys()) == expected_objects, "JOURNAL_V2_WRONG_SCHEMA", "object set mismatch")
    for statement in SCHEMA_V2:
        tokens = statement.split()
        name = tokens[2]
        _require_v2(rows[name]["sql"] == statement, "JOURNAL_V2_WRONG_SCHEMA", name)
    for table in sorted(V2_TABLES):
        for op in ("UPDATE", "DELETE"):
            tname = f"lock_v2_{table}_{op}"
            expected_sql = (
                f"CREATE TRIGGER {tname} BEFORE {op} ON {table} "
                "BEGIN SELECT RAISE(ABORT,'S9_V2_APPEND_ONLY'); END"
            )
            _require_v2(rows[tname]["sql"] == expected_sql, "JOURNAL_V2_WRONG_SCHEMA", tname)

    ident_rows = db.execute("SELECT * FROM identity").fetchall()
    _require_v2(len(ident_rows) == 1, "JOURNAL_V2_IDENTITY_CORRUPT")
    ident = dict(ident_rows[0])
    _require_v2(
        ident["schema_version"] == JOURNAL_V2_SCHEMA_VERSION
        and ident["journal_lane"] in JOURNAL_LANES
        and _identity_record_sha256(ident) == ident["identity_sha256"],
        "JOURNAL_V2_IDENTITY_CORRUPT",
    )
    return ident


def _semantic_card_view(card: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in card.items() if k != "journal_recorded_wall_ms"}


class StrategyJournalV2:
    """Append-only, crash-safe versioned SQLite journal for one strategy/version/spec."""

    def __init__(
        self,
        path: Path,
        *,
        spec: StrategySpec | None = None,
        lane: str | None = None,
        initial_observation_mode: str | None = None,
        create: bool = False,
    ) -> None:
        self.path = _validate_private_journal_path(path, create=create)
        with self.connect(write=create, initializing=create) as db:
            app_id = int(db.execute("PRAGMA application_id").fetchone()[0])
            has_objects = db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is not None
            if create and app_id == 0 and not has_objects:
                _require_v2(spec is not None, "JOURNAL_V2_SPEC_REQUIRED")
                _require_v2(lane in JOURNAL_LANES, "JOURNAL_V2_INVALID_LANE", repr(lane))
                assert spec is not None and lane is not None
                init_mode = (
                    initial_observation_mode
                    if initial_observation_mode is not None
                    else ("SHADOW_OBSERVATION" if lane == "SHADOW" else "ELIGIBLE")
                )
                _check_mode_allowed_for_lane(lane, spec.governance_ceiling, init_mode)
                for stmt in SCHEMA_V2:
                    db.execute(stmt)
                for table in sorted(V2_TABLES):
                    for op in ("UPDATE", "DELETE"):
                        db.execute(
                            f"CREATE TRIGGER lock_v2_{table}_{op} BEFORE {op} ON {table} "
                            "BEGIN SELECT RAISE(ABORT,'S9_V2_APPEND_ONLY'); END"
                        )
                db.execute(f"PRAGMA application_id={JOURNAL_V2_APP_ID}")
                db.execute(f"PRAGMA user_version={JOURNAL_V2_USER_VERSION}")
                spec_json = canonical_encode(spec.to_canonical_dict())
                rec = {
                    "schema_version": JOURNAL_V2_SCHEMA_VERSION,
                    "journal_lane": lane,
                    "strategy_id": spec.strategy_id,
                    "strategy_version": spec.version,
                    "spec_sha256": spec.spec_sha256,
                    "parameters_sha256": spec.parameters_sha256,
                    "code_sha256": spec.code_sha256,
                    "dependency_sha256": spec.dependency_sha256,
                    "governance_ceiling": spec.governance_ceiling,
                    "initial_observation_mode": init_mode,
                    "spec_json": spec_json,
                }
                rec_sha = _identity_record_sha256(rec)
                db.execute(
                    "INSERT INTO identity VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        rec["schema_version"],
                        rec["journal_lane"],
                        rec["strategy_id"],
                        rec["strategy_version"],
                        rec["spec_sha256"],
                        rec["parameters_sha256"],
                        rec["code_sha256"],
                        rec["dependency_sha256"],
                        rec["governance_ceiling"],
                        rec["initial_observation_mode"],
                        rec["spec_json"],
                        rec_sha,
                    ),
                )
            ident = _verify_v2_schema_and_identity(db)
            if spec is not None:
                _require_v2(
                    ident["strategy_id"] == spec.strategy_id
                    and ident["strategy_version"] == spec.version
                    and ident["spec_sha256"] == spec.spec_sha256
                    and ident["code_sha256"] == spec.code_sha256
                    and ident["dependency_sha256"] == spec.dependency_sha256
                    and ident["governance_ceiling"] == spec.governance_ceiling,
                    "JOURNAL_V2_IDENTITY_CONFLICT",
                )
            if lane is not None:
                _require_v2(ident["journal_lane"] == lane, "JOURNAL_V2_LANE_CONFLICT")
            self.identity: dict[str, Any] = ident

    @contextmanager
    def connect(
        self, *, write: bool = False, initializing: bool = False
    ) -> Iterator[sqlite3.Connection]:
        uri = f"{self.path.as_uri()}?mode={'rw' if write else 'ro'}"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=3.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA trusted_schema=OFF")
            if write:
                conn.execute("PRAGMA synchronous=FULL")
                mode = str(conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]).lower()
                _require_v2(mode == "delete", "JOURNAL_V2_UNSUPPORTED_JOURNAL_MODE", mode)
                conn.execute("BEGIN IMMEDIATE")
                if not initializing:
                    conn.set_authorizer(_v2_append_authorizer)
            else:
                conn.execute("PRAGMA query_only=ON")
                conn.execute("BEGIN")
            yield conn
            if write and conn.in_transaction:
                conn.execute("COMMIT")
            elif not write and conn.in_transaction:
                conn.execute("ROLLBACK")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def active_card(self, symbol: str, *, before_ms: int | None = None) -> dict[str, Any] | None:
        """Return the latest card with a non-null episode_id for symbol (optionally strictly before before_ms)."""
        require_symbol(symbol)
        with self.connect(write=False) as db:
            return self._active_card_in_tx(db, symbol, before_ms=before_ms)

    @staticmethod
    def _active_card_in_tx(
        db: sqlite3.Connection, symbol: str, *, before_ms: int | None = None
    ) -> dict[str, Any] | None:
        if before_ms is not None:
            row = db.execute(
                "SELECT payload, payload_sha FROM cards WHERE symbol=? AND episode_id IS NOT NULL "
                "AND as_of<? ORDER BY as_of DESC LIMIT 1",
                (symbol, before_ms),
            ).fetchone()
        else:
            row = db.execute(
                "SELECT payload, payload_sha FROM cards WHERE symbol=? AND episode_id IS NOT NULL "
                "ORDER BY as_of DESC LIMIT 1",
                (symbol,),
            ).fetchone()
        if row is None:
            return None
        card = json.loads(row["payload"])
        _require_v2(canonical_sha256(card) == row["payload_sha"], "JOURNAL_V2_CARD_DIGEST")
        return card

    def has_active_episode(self, symbol: str, *, before_ms: int | None = None) -> dict[str, Any] | None:
        card = self.active_card(symbol, before_ms=before_ms)
        if card is not None and card.get("episode_state") in ACTIVE_EPISODE_STATES:
            return card
        return None

    def publish_evaluation(
        self,
        *,
        identity: StrategyIdentity,
        eval_input: StrategyEvaluationInput,
        output: StrategyEvaluationOutput,
        before_commit: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Atomically validate and append one StrategyEvaluationOutput as a V2 card + events."""
        _require_v2(
            identity.strategy_id == self.identity["strategy_id"]
            and identity.strategy_version == self.identity["strategy_version"]
            and identity.spec_sha256 == self.identity["spec_sha256"]
            and identity.code_sha256 == self.identity["code_sha256"]
            and identity.dependency_sha256 == self.identity["dependency_sha256"]
            and identity.governance_ceiling == self.identity["governance_ceiling"],
            "JOURNAL_V2_IDENTITY_CONFLICT",
        )
        _check_mode_allowed_for_lane(
            self.identity["journal_lane"],
            self.identity["governance_ceiling"],
            identity.observation_mode,
        )

        symbol = require_symbol(eval_input.symbol)
        as_of_ms = require_exact_int(eval_input.cycle_ms, "cycle_ms", minimum=1)
        bar_cutoff_ms = require_exact_int(eval_input.bar_cutoff_ms, "bar_cutoff_ms", minimum=1)
        _require_v2(bar_cutoff_ms <= as_of_ms, "JOURNAL_V2_FUTURE_EVIDENCE", "bar_cutoff_ms > as_of_ms")
        evidence_sha = require_sha256(eval_input.source_publication_sha256, "source_publication_sha256")
        gen_id = require_sha256(eval_input.generation_id, "generation_id")

        # Validate causal timestamps of any bars referenced in eval_input.
        for frame, bar_seq in eval_input.bars.items():
            for bar in bar_seq:
                b_close = getattr(bar, "close_ms", getattr(bar, "end_ms", None))
                b_avail = getattr(bar, "available_ms", b_close)
                if type(b_close) is int and b_close > as_of_ms:
                    raise JournalV2Error("JOURNAL_V2_FUTURE_EVIDENCE", f"bar {frame} close_ms > as_of")
                if type(b_avail) is int and b_avail > as_of_ms:
                    raise JournalV2Error("JOURNAL_V2_FUTURE_EVIDENCE", f"bar {frame} available_ms > as_of")

        card_id = compute_v2_card_id(
            strategy_id=identity.strategy_id,
            strategy_version=identity.strategy_version,
            spec_sha256=identity.spec_sha256,
            code_sha256=identity.code_sha256,
            observation_mode=identity.observation_mode,
            symbol=symbol,
            as_of_ms=as_of_ms,
            bar_cutoff_ms=bar_cutoff_ms,
            evidence_lane=eval_input.evidence_lane,
            evidence_sha256=evidence_sha,
            generation_id=gen_id,
        )

        episode_dict = (
            json.loads(canonical_encode(output.episode)) if output.episode is not None else None
        )
        if episode_dict is not None:
            _require_v2(
                episode_dict.get("episode_id") == output.episode_id
                and episode_dict.get("symbol") == symbol
                and episode_dict.get("strategy_id") == identity.strategy_id
                and episode_dict.get("strategy_version") == identity.strategy_version
                and episode_dict.get("spec_sha256") == identity.spec_sha256
                and episode_dict.get("code_sha256") == identity.code_sha256
                and type(episode_dict.get("group_id")) is str
                and bool(episode_dict["group_id"])
                and type(episode_dict.get("opened_ms")) is int
                and type(episode_dict.get("expires_at_ms")) is int
                and 0 < episode_dict["opened_ms"] <= episode_dict["expires_at_ms"],
                "JOURNAL_V2_INVALID_EPISODE",
            )
            _require_v2(
                episode_dict["opened_ms"] <= as_of_ms,
                "JOURNAL_V2_FUTURE_EVIDENCE",
                "episode opened_ms > as_of_ms",
            )

        card_payload: dict[str, Any] = {
            "schema": CARD_V2_SCHEMA,
            "card_id": card_id,
            "journal_lane": self.identity["journal_lane"],
            "strategy_id": identity.strategy_id,
            "strategy_version": identity.strategy_version,
            "spec_sha256": identity.spec_sha256,
            "parameters_sha256": identity.parameters_sha256,
            "code_sha256": identity.code_sha256,
            "dependency_sha256": identity.dependency_sha256,
            "governance_ceiling": identity.governance_ceiling,
            "observation_mode": identity.observation_mode,
            "symbol": symbol,
            "evaluated_ms": as_of_ms,
            "bar_cutoff_ms": bar_cutoff_ms,
            "evidence_lane": eval_input.evidence_lane,
            "source_origin": eval_input.source_origin,
            "evidence_sha256": evidence_sha,
            "generation_id": gen_id,
            "market_status": output.market_status,
            "episode_id": output.episode_id,
            "episode_state": output.episode_state,
            "episode": episode_dict,
            "reasons": list(output.reasons),
            "plan": json.loads(canonical_encode(output.plan)) if output.plan is not None else None,
            "diagnostics": json.loads(canonical_encode(output.diagnostics)),
            "episode_domain": "SIGNAL_EPISODE_ONLY",
            "exchange_position_managed": False,
            "episode_domain_disclaimer": EPISODE_DOMAIN_DISCLAIMER,
            **dict(ACCOUNT_UNAVAILABLE),
            "journal_recorded_wall_ms": time.time_ns() // 1_000_000,
        }

        with self.connect(write=True) as db:
            # Check existing row for (strategy, version, spec, symbol, as_of) for idempotency vs conflict.
            existing = db.execute(
                "SELECT id, payload, payload_sha FROM cards "
                "WHERE strategy_id=? AND strategy_version=? AND spec_sha256=? AND symbol=? AND as_of=?",
                (identity.strategy_id, identity.strategy_version, identity.spec_sha256, symbol, as_of_ms),
            ).fetchone()
            if existing is not None:
                stored = json.loads(existing["payload"])
                _require_v2(
                    canonical_sha256(stored) == existing["payload_sha"],
                    "JOURNAL_V2_CARD_DIGEST",
                )
                if existing["id"] == card_id and _semantic_card_view(stored) == _semantic_card_view(card_payload):
                    return stored
                raise JournalV2Error(
                    "JOURNAL_V2_INCOMPATIBLE_DUPLICATE",
                    f"{identity.strategy_id}@{identity.strategy_version} {symbol}@{as_of_ms}",
                )

            latest = db.execute(
                "SELECT MAX(as_of) FROM cards WHERE symbol=?",
                (symbol,),
            ).fetchone()[0]
            _require_v2(
                latest is None or as_of_ms > latest,
                "JOURNAL_V2_BACKDATED_EVALUATION",
                f"as_of={as_of_ms} latest={latest}",
            )

            prior_ep_card = self._active_card_in_tx(db, symbol)
            if output.episode_id is not None:
                assert episode_dict is not None
                ep_row = db.execute(
                    "SELECT immutable, payload_sha FROM episodes WHERE id=?",
                    (output.episode_id,),
                ).fetchone()
                if ep_row is None:
                    # Brand-new episode: forbidden during DRAIN_ONLY!
                    _require_v2(
                        identity.observation_mode != "DRAIN_ONLY",
                        "JOURNAL_V2_DRAIN_NEW_EPISODE_FORBIDDEN",
                        f"{identity.strategy_id}@{identity.strategy_version} {symbol}",
                    )
                    if prior_ep_card is not None and prior_ep_card["episode_state"] in ACTIVE_EPISODE_STATES:
                        raise JournalV2Error(
                            "JOURNAL_V2_CONCURRENT_EPISODE_CONFLICT",
                            f"prior active episode {prior_ep_card['episode_id']} still open",
                        )
                    ep_json = canonical_encode(episode_dict)
                    ep_sha = canonical_sha256(episode_dict)
                    db.execute(
                        "INSERT INTO episodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            output.episode_id,
                            identity.strategy_id,
                            identity.strategy_version,
                            identity.spec_sha256,
                            identity.code_sha256,
                            identity.observation_mode,
                            symbol,
                            episode_dict["group_id"],
                            episode_dict["opened_ms"],
                            episode_dict["expires_at_ms"],
                            ep_json,
                            ep_sha,
                        ),
                    )
                else:
                    stored_ep = json.loads(ep_row["immutable"])
                    _require_v2(
                        canonical_sha256(stored_ep) == ep_row["payload_sha"],
                        "JOURNAL_V2_EPISODE_DIGEST",
                    )
                    _require_v2(
                        stored_ep == episode_dict,
                        "JOURNAL_V2_EPISODE_IMMUTABILITY_MISMATCH",
                    )
                    # Verify transition from previous card for this episode.
                    prev_state_row = db.execute(
                        "SELECT episode_state FROM cards WHERE episode_id=? ORDER BY as_of DESC LIMIT 1",
                        (output.episode_id,),
                    ).fetchone()
                    if prev_state_row is not None and prev_state_row["episode_state"] is not None:
                        prev_state = prev_state_row["episode_state"]
                        _require_v2(
                            output.episode_state in V2_TRANSITIONS[prev_state],
                            "JOURNAL_V2_ILLEGAL_EPISODE_TRANSITION",
                            f"{prev_state} -> {output.episode_state}",
                        )

            card_json = canonical_encode(card_payload)
            card_sha = canonical_sha256(card_payload)
            db.execute(
                "INSERT INTO cards VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    card_id,
                    identity.strategy_id,
                    identity.strategy_version,
                    identity.spec_sha256,
                    identity.code_sha256,
                    identity.observation_mode,
                    symbol,
                    as_of_ms,
                    bar_cutoff_ms,
                    eval_input.evidence_lane,
                    evidence_sha,
                    gen_id,
                    output.episode_id,
                    output.episode_state,
                    output.market_status,
                    card_json,
                    card_sha,
                ),
            )

            events_to_write: list[tuple[str, dict[str, Any]]] = [
                (kind, json.loads(canonical_encode(detail))) for kind, detail in output.events
            ]
            events_to_write.append(
                (
                    "PUBLICATION",
                    {
                        "status": output.market_status,
                        "episode_state": output.episode_state,
                        "evaluated_venue_ms": as_of_ms,
                        "bar_cutoff_ms": bar_cutoff_ms,
                        "recorded_wall_ms": card_payload["journal_recorded_wall_ms"],
                        "card_payload_sha256": card_sha,
                    },
                )
            )
            for idx, (kind, detail) in enumerate(events_to_write):
                self._append_event(db, identity, card_payload, kind, detail, ordinal=idx)

            if before_commit is not None:
                before_commit()
            return json.loads(card_json)

    @staticmethod
    def _append_event(
        db: sqlite3.Connection,
        identity: StrategyIdentity,
        card: Mapping[str, Any],
        kind: str,
        detail: Mapping[str, Any],
        *,
        ordinal: int,
    ) -> None:
        prior = db.execute("SELECT sha FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        prev_sha = prior["sha"] if prior is not None else None
        event_id = canonical_sha256([card["card_id"], kind, ordinal])
        envelope = {
            "id": event_id,
            "kind": kind,
            "card_id": card["card_id"],
            "episode_id": card["episode_id"],
            "strategy_id": identity.strategy_id,
            "strategy_version": identity.strategy_version,
            "spec_sha256": identity.spec_sha256,
            "code_sha256": identity.code_sha256,
            "observation_mode": identity.observation_mode,
            "evidence_lane": card["evidence_lane"],
            "detail": detail,
            "prior_sha": prev_sha,
        }
        sha = canonical_sha256(envelope)
        db.execute(
            "INSERT INTO events(event_id,card_id,episode_id,strategy_id,strategy_version,"
            "spec_sha256,code_sha256,observation_mode,kind,evidence_lane,payload,prior_sha,sha) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                event_id,
                card["card_id"],
                card["episode_id"],
                identity.strategy_id,
                identity.strategy_version,
                identity.spec_sha256,
                identity.code_sha256,
                identity.observation_mode,
                kind,
                card["evidence_lane"],
                canonical_encode(detail),
                prev_sha,
                sha,
            ),
        )


class StrategyJournalV2Reader:
    """Independent read-only verifier for QUANT_DECISION_JOURNAL_V2 SQLite files."""

    def __init__(self, path: Path) -> None:
        self.path = _validate_private_journal_path(path, create=False)
        self._identity: dict[str, Any] | None = None
        self._cards: dict[str, dict[str, Any]] = {}
        self._episodes: dict[str, dict[str, Any]] = {}
        self._events: list[dict[str, Any]] = []

    def refresh(self) -> dict[str, Any]:
        try:
            return self._refresh()
        except JournalV2Error:
            raise
        except (sqlite3.Error, ValueError, KeyError, OSError, TypeError) as exc:
            raise JournalV2Error("JOURNAL_V2_INTEGRITY_FAILURE", type(exc).__name__) from exc

    def _refresh(self) -> dict[str, Any]:
        _validate_private_journal_path(self.path, create=False)
        conn = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("BEGIN")
            ident = _verify_v2_schema_and_identity(conn)

            events: list[dict[str, Any]] = []
            cards: dict[str, dict[str, Any]] = {}
            episodes: dict[str, dict[str, Any]] = {}
            publications: dict[str, int] = {}

            prev_seq = 0
            prev_sha: str | None = None
            for row in conn.execute("SELECT * FROM events ORDER BY seq ASC"):
                seq = int(row["seq"])
                detail = json.loads(row["payload"])
                envelope = {
                    "id": row["event_id"],
                    "kind": row["kind"],
                    "card_id": row["card_id"],
                    "episode_id": row["episode_id"],
                    "strategy_id": row["strategy_id"],
                    "strategy_version": row["strategy_version"],
                    "spec_sha256": row["spec_sha256"],
                    "code_sha256": row["code_sha256"],
                    "observation_mode": row["observation_mode"],
                    "evidence_lane": row["evidence_lane"],
                    "detail": detail,
                    "prior_sha": row["prior_sha"],
                }
                _require_v2(
                    seq == prev_seq + 1
                    and row["prior_sha"] == prev_sha
                    and canonical_sha256(envelope) == row["sha"],
                    "JOURNAL_V2_EVENT_DIGEST",
                )
                _require_v2(
                    row["strategy_id"] == ident["strategy_id"]
                    and row["strategy_version"] == ident["strategy_version"]
                    and row["spec_sha256"] == ident["spec_sha256"]
                    and row["code_sha256"] == ident["code_sha256"],
                    "JOURNAL_V2_EVENT_IDENTITY_MISMATCH",
                )
                _check_mode_allowed_for_lane(
                    ident["journal_lane"], ident["governance_ceiling"], row["observation_mode"]
                )
                prev_seq = seq
                prev_sha = row["sha"]
                events.append({**envelope, "sequence": seq, "sha256": prev_sha})

                cid = row["card_id"]
                if cid not in cards:
                    cards[cid] = self._verify_card(conn, cid, ident)
                card = cards[cid]
                _require_v2(
                    card["episode_id"] == row["episode_id"]
                    and card["observation_mode"] == row["observation_mode"]
                    and card["evidence_lane"] == row["evidence_lane"],
                    "JOURNAL_V2_EVENT_CARD_BINDING",
                )

                ep_id = row["episode_id"]
                if ep_id is not None and ep_id not in episodes:
                    episodes[ep_id] = self._verify_episode(conn, ep_id, card["symbol"], ident)

                if row["kind"] == "PUBLICATION":
                    _require_v2(
                        cid not in publications
                        and detail.get("evaluated_venue_ms") == card["evaluated_ms"]
                        and detail.get("bar_cutoff_ms") == card["bar_cutoff_ms"]
                        and detail.get("status") == card["market_status"]
                        and detail.get("card_payload_sha256") == canonical_sha256(card),
                        "JOURNAL_V2_PUBLICATION_BINDING",
                    )
                    publications[cid] = seq

            _require_v2(set(cards.keys()) == set(publications.keys()), "JOURNAL_V2_ORPHAN_CARD")
            card_count = int(conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0])
            ep_count = int(conn.execute("SELECT COUNT(*) FROM episodes").fetchone()[0])
            _require_v2(
                card_count == len(cards) and ep_count == len(episodes),
                "JOURNAL_V2_ORPHAN_RECORD",
            )

            # Verify episode transitions across card timeline per episode.
            by_episode: dict[str, list[dict[str, Any]]] = {}
            for card in sorted(cards.values(), key=lambda c: (c["evaluated_ms"], c["card_id"])):
                if card["episode_id"] is not None:
                    by_episode.setdefault(card["episode_id"], []).append(card)
            for ep_id, ep_cards in by_episode.items():
                ep_record = episodes[ep_id]
                prev_state: str | None = None
                for c in ep_cards:
                    _require_v2(c["episode"] == ep_record, "JOURNAL_V2_EPISODE_IMMUTABILITY_MISMATCH")
                    cur_state = c["episode_state"]
                    _require_v2(cur_state in EPISODE_STATES, "JOURNAL_V2_INVALID_EPISODE_STATE")
                    if prev_state is not None:
                        _require_v2(
                            cur_state in V2_TRANSITIONS[prev_state],
                            "JOURNAL_V2_ILLEGAL_EPISODE_TRANSITION",
                        )
                    prev_state = cur_state

            self._identity = ident
            self._cards = cards
            self._episodes = episodes
            self._events = events
            return copy.deepcopy(ident)
        finally:
            conn.close()

    @staticmethod
    def _verify_card(
        conn: sqlite3.Connection, card_id: str, ident: Mapping[str, Any]
    ) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone()
        _require_v2(row is not None, "JOURNAL_V2_CARD_MISSING")
        assert row is not None
        card = json.loads(row["payload"])
        _require_v2(canonical_sha256(card) == row["payload_sha"], "JOURNAL_V2_CARD_DIGEST")
        expected_id = compute_v2_card_id(
            strategy_id=card["strategy_id"],
            strategy_version=card["strategy_version"],
            spec_sha256=card["spec_sha256"],
            code_sha256=card["code_sha256"],
            observation_mode=card["observation_mode"],
            symbol=card["symbol"],
            as_of_ms=card["evaluated_ms"],
            bar_cutoff_ms=card["bar_cutoff_ms"],
            evidence_lane=card["evidence_lane"],
            evidence_sha256=card["evidence_sha256"],
            generation_id=card["generation_id"],
        )
        _require_v2(
            card.get("schema") == CARD_V2_SCHEMA
            and card["card_id"] == card_id == expected_id
            and card["strategy_id"] == row["strategy_id"] == ident["strategy_id"]
            and card["strategy_version"] == row["strategy_version"] == ident["strategy_version"]
            and card["spec_sha256"] == row["spec_sha256"] == ident["spec_sha256"]
            and card["code_sha256"] == row["code_sha256"] == ident["code_sha256"]
            and card["observation_mode"] == row["observation_mode"]
            and card["symbol"] == row["symbol"]
            and card["evaluated_ms"] == row["as_of"]
            and card["bar_cutoff_ms"] == row["bar_cutoff_ms"]
            and card["bar_cutoff_ms"] <= card["evaluated_ms"]
            and card["evidence_lane"] == row["evidence_lane"]
            and card["evidence_sha256"] == row["evidence_sha256"]
            and card["generation_id"] == row["generation_id"]
            and card["episode_id"] == row["episode_id"]
            and card["episode_state"] == row["episode_state"]
            and card["market_status"] == row["market_status"]
            and card["market_status"] in MARKET_STATUSES,
            "JOURNAL_V2_CARD_BINDING_MISMATCH",
        )
        _check_mode_allowed_for_lane(
            ident["journal_lane"], ident["governance_ceiling"], card["observation_mode"]
        )
        return card

    @staticmethod
    def _verify_episode(
        conn: sqlite3.Connection, episode_id: str, symbol: str, ident: Mapping[str, Any]
    ) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM episodes WHERE id=?", (episode_id,)).fetchone()
        _require_v2(row is not None, "JOURNAL_V2_EPISODE_MISSING")
        assert row is not None
        ep = json.loads(row["immutable"])
        _require_v2(
            canonical_sha256(ep) == row["payload_sha"]
            and ep["episode_id"] == episode_id
            and ep["symbol"] == row["symbol"] == symbol
            and ep["strategy_id"] == row["strategy_id"] == ident["strategy_id"]
            and ep["strategy_version"] == row["strategy_version"] == ident["strategy_version"]
            and ep["spec_sha256"] == row["spec_sha256"] == ident["spec_sha256"]
            and ep["code_sha256"] == row["code_sha256"] == ident["code_sha256"]
            and ep["group_id"] == row["group_id"]
            and ep["opened_ms"] == row["opened_ms"]
            and ep["expires_at_ms"] == row["expires_at_ms"],
            "JOURNAL_V2_EPISODE_DIGEST",
        )
        return ep

    def identity(self) -> dict[str, Any]:
        self.refresh()
        assert self._identity is not None
        return copy.deepcopy(self._identity)

    def cards(self, *, symbol: str | None = None, as_of_ms: int | None = None) -> list[dict[str, Any]]:
        self.refresh()
        items = [
            card
            for card in self._cards.values()
            if (symbol is None or card["symbol"] == symbol)
            and (as_of_ms is None or card["evaluated_ms"] <= as_of_ms)
        ]
        return copy.deepcopy(sorted(items, key=lambda c: (c["evaluated_ms"], c["card_id"])))

    def card(self, card_id: str) -> dict[str, Any] | None:
        self.refresh()
        found = self._cards.get(card_id)
        return copy.deepcopy(found) if found is not None else None

    def episodes(self) -> dict[str, dict[str, Any]]:
        self.refresh()
        return copy.deepcopy(self._episodes)

    def events(self) -> list[dict[str, Any]]:
        self.refresh()
        return copy.deepcopy(self._events)


class ReplayJournalV2(StrategyJournalV2):
    """In-memory Journal V2 mirror used solely for deterministic historical replay."""

    def __init__(self, spec: StrategySpec, *, lane: str, initial_observation_mode: str) -> None:
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        for stmt in SCHEMA_V2:
            self.db.execute(stmt)
        for table in sorted(V2_TABLES):
            for op in ("UPDATE", "DELETE"):
                self.db.execute(
                    f"CREATE TRIGGER lock_v2_{table}_{op} BEFORE {op} ON {table} "
                    "BEGIN SELECT RAISE(ABORT,'S9_V2_APPEND_ONLY'); END"
                )
        spec_json = canonical_encode(spec.to_canonical_dict())
        rec = {
            "schema_version": JOURNAL_V2_SCHEMA_VERSION,
            "journal_lane": lane,
            "strategy_id": spec.strategy_id,
            "strategy_version": spec.version,
            "spec_sha256": spec.spec_sha256,
            "parameters_sha256": spec.parameters_sha256,
            "code_sha256": spec.code_sha256,
            "dependency_sha256": spec.dependency_sha256,
            "governance_ceiling": spec.governance_ceiling,
            "initial_observation_mode": initial_observation_mode,
            "spec_json": spec_json,
        }
        rec["identity_sha256"] = _identity_record_sha256(rec)
        self.db.execute(
            "INSERT INTO identity VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            tuple(
                rec[k]
                for k in (
                    "schema_version",
                    "journal_lane",
                    "strategy_id",
                    "strategy_version",
                    "spec_sha256",
                    "parameters_sha256",
                    "code_sha256",
                    "dependency_sha256",
                    "governance_ceiling",
                    "initial_observation_mode",
                    "spec_json",
                    "identity_sha256",
                )
            ),
        )
        self.db.commit()
        self.identity = rec

    @contextmanager
    def connect(
        self, *, write: bool = False, initializing: bool = False
    ) -> Iterator[sqlite3.Connection]:
        with self.db:
            if write:
                self.db.execute("BEGIN IMMEDIATE")
            yield self.db

    def close(self) -> None:
        self.db.close()


def replay_journal_v2(
    journal_path: Path,
    *,
    input_provider: Callable[[Mapping[str, Any], Mapping[str, Any] | None], StrategyEvaluationInput],
    catalog: StrategyCatalog = DEFAULT_STRATEGY_CATALOG,
    card_id: str | None = None,
    symbol: str | None = None,
) -> dict[str, Any]:
    """Deterministically replay a V2 journal using exact retained catalog code/spec.

    Raises JournalV2Error("REPLAY_VERSION_UNAVAILABLE") if the exact historical
    (strategy_id, version, spec_sha256, code_sha256) entry is absent from catalog,
    and JournalV2Error("REPLAY_MISMATCH") on any card divergence.
    """
    reader = StrategyJournalV2Reader(journal_path)
    ident = reader.identity()
    history = reader.cards(symbol=symbol)
    target = reader.card(card_id) if card_id is not None else (history[-1] if history else None)
    _require_v2(target is not None, "JOURNAL_V2_CARD_UNKNOWN")
    assert target is not None

    try:
        entry = catalog.resolve_for_replay(
            strategy_id=ident["strategy_id"],
            version=ident["strategy_version"],
            spec_sha256=ident["spec_sha256"],
            code_sha256=ident["code_sha256"],
        )
    except StrategyContractError as exc:
        raise JournalV2Error(exc.code, exc.detail) from exc

    strategy = entry.instantiate()
    replay_db = ReplayJournalV2(
        entry.spec,
        lane=ident["journal_lane"],
        initial_observation_mode=ident["initial_observation_mode"],
    )
    replayed_count = 0
    try:
        for expected in reader.cards(symbol=target["symbol"], as_of_ms=target["evaluated_ms"]):
            prior_card = replay_db.active_card(expected["symbol"])
            eval_input = input_provider(expected, prior_card)
            strategy_identity = entry.spec.identity(expected["observation_mode"])
            if expected["market_status"] == "SHADOW_EVAL_ERROR":
                # Re-execute shadow strategy and verify deterministic fault reproduction.
                caught_type: str | None = None
                try:
                    strategy.evaluate_cycle(eval_input)
                except Exception as exc:  # noqa: BLE001 — intentional shadow fault replay boundary
                    caught_type = type(exc).__name__
                expected_type = (expected.get("diagnostics") or {}).get("error_type")
                _require_v2(
                    caught_type is not None and caught_type == expected_type,
                    "REPLAY_MISMATCH",
                    f"expected shadow fault {expected_type!r}, got {caught_type!r}",
                )
                rebuilt = replay_db.publish_evaluation(
                    identity=strategy_identity,
                    eval_input=eval_input,
                    output=StrategyEvaluationOutput(
                        market_status="SHADOW_EVAL_ERROR",
                        reasons=tuple(expected["reasons"]),
                        diagnostics=expected["diagnostics"],
                        events=(("SHADOW_EVAL_ERROR", expected["diagnostics"]),),
                    ),
                )
            elif expected["market_status"] == "SKIPPED_OFF_SCHEDULE":
                _require_v2(
                    not entry.spec.data_requirements.accepts_decision_time(eval_input.cycle_ms),
                    "REPLAY_MISMATCH",
                    f"on-schedule tick {eval_input.cycle_ms} recorded as SKIPPED_OFF_SCHEDULE",
                )
                rebuilt = replay_db.publish_evaluation(
                    identity=strategy_identity,
                    eval_input=eval_input,
                    output=StrategyEvaluationOutput(
                        market_status="SKIPPED_OFF_SCHEDULE",
                        episode_id=expected["episode_id"],
                        episode_state=expected["episode_state"],
                        episode=expected["episode"],
                        reasons=tuple(expected["reasons"]),
                        diagnostics=expected["diagnostics"],
                        events=(("SKIPPED_OFF_SCHEDULE", expected["diagnostics"]),),
                    ),
                )
            else:
                output = strategy.evaluate_cycle(eval_input)
                rebuilt = replay_db.publish_evaluation(
                    identity=strategy_identity,
                    eval_input=eval_input,
                    output=output,
                )
            if _semantic_card_view(rebuilt) != _semantic_card_view(expected):
                raise JournalV2Error(
                    "REPLAY_MISMATCH",
                    f"card_id={expected['card_id']} symbol={expected['symbol']} as_of={expected['evaluated_ms']}",
                )
            replayed_count += 1
    finally:
        replay_db.close()

    return {
        "status": "REPLAY_MATCH",
        "card_id": target["card_id"],
        "symbol": target["symbol"],
        "strategy_id": ident["strategy_id"],
        "strategy_version": ident["strategy_version"],
        "spec_sha256": ident["spec_sha256"],
        "code_sha256": ident["code_sha256"],
        "journal_lane": ident["journal_lane"],
        "replayed_cards": replayed_count,
    }


# ---------------------------------------------------------------------------
# E2-A02: Separate append-only V2 Cycle Completion / Partial-Halt Receipt Store
# (ZERO edits to frozen legacy decision.sqlite DDL or StrategyJournalV2 SCHEMA_V2)
# ---------------------------------------------------------------------------

CYCLE_RECEIPT_V2_APP_ID = 0x51533943  # 'QS9C'
CYCLE_RECEIPT_V2_USER_VERSION = 2
CYCLE_RECEIPT_V2_SCHEMA = "QUANT_CYCLE_RECEIPT_V2"
CYCLE_PUBLICATION_V1_SCHEMA = "QUANT_S9_CYCLE_PUBLICATION_V1"
DEDUP_SCOPE_IN_PROCESS = "IN_PROCESS_LOGICAL_CANDIDATE_ID_ONLY_NO_EXTERNAL_DELIVERY"

CYCLE_RECEIPT_STATUSES: frozenset[str] = frozenset(
    {
        "CYCLE_STARTED",
        "STEP_COMMITTED",
        "CYCLE_COMPLETED",
        "CYCLE_PARTIAL_HALTED",
        "CYCLE_PUBLICATION_BLOCKED",
        "CYCLE_ABORTED_PRE_COMMIT",
        "CYCLE_RECOVERED_COMPLETED",
        "CYCLE_RECOVERY_HALTED",
    }
)
TERMINAL_COMPLETED_CYCLE_STATUSES: frozenset[str] = frozenset(
    {"CYCLE_COMPLETED", "CYCLE_RECOVERED_COMPLETED"}
)
TERMINAL_RESOLVED_CYCLE_STATUSES: frozenset[str] = frozenset(
    {"CYCLE_COMPLETED", "CYCLE_RECOVERED_COMPLETED", "CYCLE_ABORTED_PRE_COMMIT"}
)
UNRESOLVED_CYCLE_STATUSES: frozenset[str] = frozenset(
    {
        "CYCLE_STARTED",
        "STEP_COMMITTED",
        "CYCLE_PARTIAL_HALTED",
        "CYCLE_PUBLICATION_BLOCKED",
        "CYCLE_RECOVERY_HALTED",
    }
)

SCHEMA_CYCLE_RECEIPT_V2: tuple[str, ...] = (
    """CREATE TABLE cycle_receipt_meta (
        schema_version TEXT NOT NULL,
        meta_sha256 TEXT NOT NULL
    )""",
    """CREATE TABLE cycle_receipt_events (
        seq INTEGER PRIMARY KEY,
        receipt_id TEXT NOT NULL UNIQUE,
        cycle_id TEXT NOT NULL,
        cycle_ms INTEGER NOT NULL,
        bar_cutoff_ms INTEGER NOT NULL,
        generation_id TEXT NOT NULL,
        source_publication_sha256 TEXT NOT NULL,
        boundary_digest TEXT NOT NULL,
        recovery_identity_id TEXT NOT NULL,
        selection_id TEXT NOT NULL,
        selection_generation INTEGER NOT NULL,
        selection_canonical_sha256 TEXT NOT NULL,
        approval_raw_sha256 TEXT,
        status TEXT NOT NULL CHECK(status IN (
            'CYCLE_STARTED',
            'STEP_COMMITTED',
            'CYCLE_COMPLETED',
            'CYCLE_PARTIAL_HALTED',
            'CYCLE_PUBLICATION_BLOCKED',
            'CYCLE_ABORTED_PRE_COMMIT',
            'CYCLE_RECOVERED_COMPLETED',
            'CYCLE_RECOVERY_HALTED'
        )),
        origin_strategy_id TEXT NOT NULL,
        origin_strategy_version TEXT NOT NULL,
        origin_spec_sha256 TEXT NOT NULL,
        origin_code_sha256 TEXT NOT NULL,
        halt_classification TEXT,
        halt_error_code TEXT,
        logical_publication_id TEXT,
        payload TEXT NOT NULL,
        payload_sha TEXT NOT NULL,
        prior_sha TEXT,
        sha TEXT NOT NULL
    )""",
    "CREATE INDEX cr_v2_cycle_id_seq ON cycle_receipt_events(cycle_id, seq)",
    "CREATE INDEX cr_v2_cycle_ms_seq ON cycle_receipt_events(cycle_ms, seq)",
)

CR_V2_TABLES: frozenset[str] = frozenset({"cycle_receipt_meta", "cycle_receipt_events"})
CR_V2_INDEXES: frozenset[str] = frozenset({"cr_v2_cycle_id_seq", "cr_v2_cycle_ms_seq"})
CR_V2_LOCKS: frozenset[str] = frozenset(
    f"lock_cr_v2_{table}_{op}" for table in CR_V2_TABLES for op in ("UPDATE", "DELETE")
)


def cycle_receipt_store_path(root: Path) -> Path:
    """Canonical private path for separate V2 cycle completion/partial-halt receipts."""
    return Path(os.path.abspath(root)) / "runtime" / "cycle_receipts_v2.sqlite"


def compute_cycle_logical_publication_id(
    cycle_id: str, production_card_ids: Sequence[str]
) -> str:
    """Deterministic exactly-once logical publication identity for a completed cycle."""
    require_sha256(cycle_id, "cycle_id")
    deduped = list(dict.fromkeys(str(cid) for cid in production_card_ids))
    return canonical_sha256([CYCLE_PUBLICATION_V1_SCHEMA, cycle_id, deduped])


def compute_cycle_receipt_id(
    *,
    cycle_id: str,
    status: str,
    completed_steps: Sequence[Mapping[str, Any]],
    pending_steps: Sequence[Mapping[str, Any]],
    halt_classification: str | None,
    halt_error_code: str | None,
    logical_publication_id: str | None,
) -> str:
    """Deterministic logical receipt identity (idempotent across repeated recovery/replays)."""
    require_sha256(cycle_id, "cycle_id")
    _require_v2(status in CYCLE_RECEIPT_STATUSES, "CYCLE_RECEIPT_INVALID_STATUS", repr(status))
    # For completed cycles (initial or recovered), pin receipt identity to the logical completion
    # outcome so repeated recovery/replay produces an identical logical receipt identity.
    normalized_status = (
        "CYCLE_COMPLETED_LOGICAL" if status in TERMINAL_COMPLETED_CYCLE_STATUSES else status
    )
    return canonical_sha256(
        [
            CYCLE_RECEIPT_V2_SCHEMA,
            cycle_id,
            normalized_status,
            [dict(s) for s in completed_steps],
            [dict(s) for s in pending_steps],
            halt_classification,
            halt_error_code,
            logical_publication_id,
        ]
    )


def _cr_v2_append_authorizer(
    action: int, table: str | None, column: str | None, database: str | None, source: str | None
) -> int:
    allowed = {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        sqlite3.SQLITE_TRANSACTION,
        sqlite3.SQLITE_PRAGMA,
    }
    if action in allowed and (action != sqlite3.SQLITE_PRAGMA or column is None):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_INSERT and database == "main" and table == "cycle_receipt_events":
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _verify_cycle_receipt_schema(db: sqlite3.Connection) -> dict[str, Any]:
    app_id = int(db.execute("PRAGMA application_id").fetchone()[0])
    user_version = int(db.execute("PRAGMA user_version").fetchone()[0])
    _require_v2(
        app_id == CYCLE_RECEIPT_V2_APP_ID and user_version == CYCLE_RECEIPT_V2_USER_VERSION,
        "CYCLE_RECEIPT_WRONG_SCHEMA",
        f"app_id={app_id} user_version={user_version}",
    )
    rows = {
        row["name"]: row
        for row in db.execute(
            "SELECT type, name, sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    expected_objects = CR_V2_TABLES | CR_V2_INDEXES | CR_V2_LOCKS
    _require_v2(
        set(rows.keys()) == expected_objects, "CYCLE_RECEIPT_WRONG_SCHEMA", "object set mismatch"
    )
    for statement in SCHEMA_CYCLE_RECEIPT_V2:
        name = statement.split()[2]
        _require_v2(rows[name]["sql"] == statement, "CYCLE_RECEIPT_WRONG_SCHEMA", name)
    for table in sorted(CR_V2_TABLES):
        for op in ("UPDATE", "DELETE"):
            tname = f"lock_cr_v2_{table}_{op}"
            expected_sql = (
                f"CREATE TRIGGER {tname} BEFORE {op} ON {table} "
                "BEGIN SELECT RAISE(ABORT,'S9_CYCLE_RECEIPT_APPEND_ONLY'); END"
            )
            _require_v2(rows[tname]["sql"] == expected_sql, "CYCLE_RECEIPT_WRONG_SCHEMA", tname)
    meta_rows = db.execute("SELECT * FROM cycle_receipt_meta").fetchall()
    _require_v2(len(meta_rows) == 1, "CYCLE_RECEIPT_META_CORRUPT")
    meta = dict(meta_rows[0])
    expected_meta_sha = canonical_sha256({"schema_version": CYCLE_RECEIPT_V2_SCHEMA})
    _require_v2(
        meta["schema_version"] == CYCLE_RECEIPT_V2_SCHEMA
        and meta["meta_sha256"] == expected_meta_sha,
        "CYCLE_RECEIPT_META_CORRUPT",
    )
    return meta


def _semantic_receipt_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if k != "recorded_wall_ms"}


def _receipt_envelope_sha(
    *,
    receipt_id: str,
    cycle_id: str,
    cycle_ms: int,
    bar_cutoff_ms: int,
    generation_id: str,
    source_publication_sha256: str,
    boundary_digest: str,
    recovery_identity_id: str,
    selection_id: str,
    selection_generation: int,
    selection_canonical_sha256: str,
    approval_raw_sha256: str | None,
    status: str,
    origin_strategy_id: str,
    origin_strategy_version: str,
    origin_spec_sha256: str,
    origin_code_sha256: str,
    halt_classification: str | None,
    halt_error_code: str | None,
    logical_publication_id: str | None,
    payload_sha: str,
    prior_sha: str | None,
) -> str:
    return canonical_sha256(
        {
            "receipt_id": receipt_id,
            "cycle_id": cycle_id,
            "cycle_ms": cycle_ms,
            "bar_cutoff_ms": bar_cutoff_ms,
            "generation_id": generation_id,
            "source_publication_sha256": source_publication_sha256,
            "boundary_digest": boundary_digest,
            "recovery_identity_id": recovery_identity_id,
            "selection_id": selection_id,
            "selection_generation": selection_generation,
            "selection_canonical_sha256": selection_canonical_sha256,
            "approval_raw_sha256": approval_raw_sha256,
            "status": status,
            "origin_strategy_id": origin_strategy_id,
            "origin_strategy_version": origin_strategy_version,
            "origin_spec_sha256": origin_spec_sha256,
            "origin_code_sha256": origin_code_sha256,
            "halt_classification": halt_classification,
            "halt_error_code": halt_error_code,
            "logical_publication_id": logical_publication_id,
            "payload_sha": payload_sha,
            "prior_sha": prior_sha,
        }
    )


class CycleReceiptStoreV2:
    """Append-only, hash-chained SQLite store for durable S9 cycle completion & partial-halt receipts."""

    def __init__(self, path: Path, *, create: bool = False) -> None:
        try:
            self.path = _validate_private_journal_path(path, create=create)
            with self.connect(write=create, initializing=create) as db:
                app_id = int(db.execute("PRAGMA application_id").fetchone()[0])
                has_objects = db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is not None
                if create and app_id == 0 and not has_objects:
                    for stmt in SCHEMA_CYCLE_RECEIPT_V2:
                        db.execute(stmt)
                    for table in sorted(CR_V2_TABLES):
                        for op in ("UPDATE", "DELETE"):
                            db.execute(
                                f"CREATE TRIGGER lock_cr_v2_{table}_{op} BEFORE {op} ON {table} "
                                "BEGIN SELECT RAISE(ABORT,'S9_CYCLE_RECEIPT_APPEND_ONLY'); END"
                            )
                    db.execute(f"PRAGMA application_id={CYCLE_RECEIPT_V2_APP_ID}")
                    db.execute(f"PRAGMA user_version={CYCLE_RECEIPT_V2_USER_VERSION}")
                    meta_sha = canonical_sha256({"schema_version": CYCLE_RECEIPT_V2_SCHEMA})
                    db.execute(
                        "INSERT INTO cycle_receipt_meta VALUES (?,?)",
                        (CYCLE_RECEIPT_V2_SCHEMA, meta_sha),
                    )
                self.meta = _verify_cycle_receipt_schema(db)
        except JournalV2Error:
            raise
        except (sqlite3.Error, OSError) as exc:
            raise JournalV2Error("CYCLE_RECEIPT_PERSISTENCE_FAILED", str(exc)) from exc

    @contextmanager
    def connect(
        self, *, write: bool = False, initializing: bool = False
    ) -> Iterator[sqlite3.Connection]:
        uri = f"{self.path.as_uri()}?mode={'rw' if write else 'ro'}"
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=3.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA trusted_schema=OFF")
            if write:
                conn.execute("PRAGMA synchronous=FULL")
                mode = str(conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]).lower()
                _require_v2(mode == "delete", "CYCLE_RECEIPT_UNSUPPORTED_JOURNAL_MODE", mode)
                conn.execute("BEGIN IMMEDIATE")
                if not initializing:
                    conn.set_authorizer(_cr_v2_append_authorizer)
            else:
                conn.execute("PRAGMA query_only=ON")
                conn.execute("BEGIN")
            yield conn
            if write and conn.in_transaction:
                conn.execute("COMMIT")
            elif not write and conn.in_transaction:
                conn.execute("ROLLBACK")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def append_event(
        self,
        *,
        boundary_dict: Mapping[str, Any],
        status: str,
        completed_steps: Sequence[Mapping[str, Any]],
        pending_steps: Sequence[Mapping[str, Any]],
        committed_card_ids: Sequence[str],
        production_card_ids: Sequence[str],
        publication_suppressed: bool,
        logical_publication_id: str | None,
        halt_classification: str | None = None,
        halt_error_code: str | None = None,
        halt_error_detail: str | None = None,
        deferred_next_generation: Mapping[str, Any] | None = None,
        shadow_outcomes: Sequence[Mapping[str, Any]] = (),
        reconciliation_detail: Mapping[str, Any] | None = None,
        final_publication_approval: Mapping[str, Any] | None = None,
        before_commit: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Atomically append one immutable cycle receipt event with deterministic idempotency."""
        _require_v2(status in CYCLE_RECEIPT_STATUSES, "CYCLE_RECEIPT_INVALID_STATUS", repr(status))
        try:
            verified_boundary = cycle_boundary_from_dict(boundary_dict)
        except SelectionError as exc:
            raise JournalV2Error("CYCLE_RECEIPT_BOUNDARY_INVALID", str(exc)) from exc

        cycle_id = verified_boundary.cycle_id
        cycle_ms = verified_boundary.cycle_ms
        bar_cutoff_ms = verified_boundary.bar_cutoff_ms
        generation_id = verified_boundary.generation_id
        source_pub_sha = verified_boundary.source_publication_sha256
        boundary_digest = verified_boundary.boundary_digest
        selection_id = verified_boundary.selection_id
        selection_generation = verified_boundary.selection_generation
        selection_canon_sha = verified_boundary.selection_canonical_sha256
        approval_raw_sha = verified_boundary.approval_raw_sha256
        elig_ident = verified_boundary.eligible_identity
        origin_strategy_id = str(elig_ident["strategy_id"])
        origin_strategy_version = str(elig_ident["strategy_version"])
        origin_spec_sha = require_sha256(elig_ident["spec_sha256"], "origin_spec_sha256")
        origin_code_sha = require_sha256(elig_ident["code_sha256"], "origin_code_sha256")

        if status in TERMINAL_COMPLETED_CYCLE_STATUSES:
            _require_v2(
                not publication_suppressed and logical_publication_id is not None,
                "CYCLE_RECEIPT_PUBLICATION_ID_REQUIRED",
            )
            _require_v2(
                isinstance(final_publication_approval, Mapping)
                and final_publication_approval.get("approved") is True,
                "CYCLE_RECEIPT_FINAL_APPROVAL_REQUIRED",
            )
        else:
            _require_v2(
                publication_suppressed and logical_publication_id is None,
                "CYCLE_RECEIPT_NON_TERMINAL_MUST_SUPPRESS_PUBLICATION",
            )

        norm_completed = [json.loads(canonical_encode(dict(s))) for s in completed_steps]
        norm_pending = [json.loads(canonical_encode(dict(s))) for s in pending_steps]
        norm_committed_ids = list(dict.fromkeys(str(c) for c in committed_card_ids))
        norm_prod_ids = list(dict.fromkeys(str(c) for c in production_card_ids))
        if publication_suppressed:
            _require_v2(len(norm_prod_ids) == 0, "CYCLE_RECEIPT_SUPPRESSED_MUST_HAVE_NO_PROD_IDS")

        recovery_ident = build_recovery_identity(
            verified_boundary,
            completed_steps=norm_completed,
            pending_steps=norm_pending,
        )
        recovery_ident_dict = recovery_ident.to_canonical_dict()
        recovery_identity_id = recovery_ident.recovery_identity_id

        receipt_id = compute_cycle_receipt_id(
            cycle_id=cycle_id,
            status=status,
            completed_steps=norm_completed,
            pending_steps=norm_pending,
            halt_classification=halt_classification,
            halt_error_code=halt_error_code,
            logical_publication_id=logical_publication_id,
        )

        payload: dict[str, Any] = {
            "schema": CYCLE_RECEIPT_V2_SCHEMA,
            "receipt_id": receipt_id,
            "cycle_id": cycle_id,
            "status": status,
            "boundary_identity": json.loads(canonical_encode(verified_boundary.to_canonical_dict())),
            "recovery_identity_id": recovery_identity_id,
            "recovery_identity": recovery_ident_dict,
            "origin_strategy_identity": {
                "strategy_id": origin_strategy_id,
                "strategy_version": origin_strategy_version,
                "spec_sha256": origin_spec_sha,
                "code_sha256": origin_code_sha,
            },
            "source_generation_id": generation_id,
            "source_publication_sha256": source_pub_sha,
            "completed_steps": norm_completed,
            "pending_steps": norm_pending,
            "committed_card_ids": norm_committed_ids,
            "production_card_ids_deduped": norm_prod_ids,
            "publication_suppressed": bool(publication_suppressed),
            "logical_publication_id": logical_publication_id,
            "final_publication_approval": (
                json.loads(canonical_encode(dict(final_publication_approval)))
                if final_publication_approval is not None
                else None
            ),
            "halt_classification": halt_classification,
            "halt_error_code": halt_error_code,
            "halt_error_detail": halt_error_detail,
            "deferred_next_generation": (
                json.loads(canonical_encode(dict(deferred_next_generation)))
                if deferred_next_generation is not None
                else None
            ),
            "shadow_outcomes": [json.loads(canonical_encode(dict(s))) for s in shadow_outcomes],
            "reconciliation_detail": (
                json.loads(canonical_encode(dict(reconciliation_detail)))
                if reconciliation_detail is not None
                else None
            ),
            "dedup_scope": DEDUP_SCOPE_IN_PROCESS,
            "external_delivery_wired": False,
            "cross_database_atomicity_claimed": False,
            "recorded_wall_ms": time.time_ns() // 1_000_000,
        }
        payload_json = canonical_encode(payload)
        payload_sha = canonical_sha256(payload)

        try:
            with self.connect(write=True) as db:
                existing = db.execute(
                    "SELECT payload, payload_sha FROM cycle_receipt_events WHERE receipt_id=?",
                    (receipt_id,),
                ).fetchone()
                if existing is not None:
                    stored = json.loads(existing["payload"])
                    _require_v2(
                        canonical_sha256(stored) == existing["payload_sha"],
                        "CYCLE_RECEIPT_PAYLOAD_DIGEST",
                    )
                    if _semantic_receipt_payload(stored) == _semantic_receipt_payload(payload):
                        return stored
                    s_sem = _semantic_receipt_payload(stored)
                    p_sem = _semantic_receipt_payload(payload)
                    if (
                        stored.get("status") in TERMINAL_COMPLETED_CYCLE_STATUSES
                        and status in TERMINAL_COMPLETED_CYCLE_STATUSES
                        and {
                            k: v
                            for k, v in s_sem.items()
                            if k not in {"status", "reconciliation_detail", "final_publication_approval"}
                        }
                        == {
                            k: v
                            for k, v in p_sem.items()
                            if k not in {"status", "reconciliation_detail", "final_publication_approval"}
                        }
                    ):
                        return stored
                    if (
                        stored.get("status") == status
                        and status in {"CYCLE_RECOVERY_HALTED", "CYCLE_PUBLICATION_BLOCKED"}
                        and (
                            status != "CYCLE_PUBLICATION_BLOCKED"
                            or (
                                (
                                    stored.get("final_publication_approval") is None
                                    or stored["final_publication_approval"].get("approved") is False
                                )
                                and (
                                    payload.get("final_publication_approval") is None
                                    or payload["final_publication_approval"].get("approved") is False
                                )
                            )
                        )
                        and {
                            k: v
                            for k, v in s_sem.items()
                            if k
                            not in {
                                "halt_error_detail",
                                "reconciliation_detail",
                                "final_publication_approval",
                            }
                        }
                        == {
                            k: v
                            for k, v in p_sem.items()
                            if k
                            not in {
                                "halt_error_detail",
                                "reconciliation_detail",
                                "final_publication_approval",
                            }
                        }
                    ):
                        return stored
                    raise JournalV2Error("CYCLE_RECEIPT_CONFLICT", receipt_id)

                prior = db.execute(
                    "SELECT sha FROM cycle_receipt_events ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                prior_sha = prior["sha"] if prior is not None else None
                sha = _receipt_envelope_sha(
                    receipt_id=receipt_id,
                    cycle_id=cycle_id,
                    cycle_ms=cycle_ms,
                    bar_cutoff_ms=bar_cutoff_ms,
                    generation_id=generation_id,
                    source_publication_sha256=source_pub_sha,
                    boundary_digest=boundary_digest,
                    recovery_identity_id=recovery_identity_id,
                    selection_id=selection_id,
                    selection_generation=selection_generation,
                    selection_canonical_sha256=selection_canon_sha,
                    approval_raw_sha256=approval_raw_sha,
                    status=status,
                    origin_strategy_id=origin_strategy_id,
                    origin_strategy_version=origin_strategy_version,
                    origin_spec_sha256=origin_spec_sha,
                    origin_code_sha256=origin_code_sha,
                    halt_classification=halt_classification,
                    halt_error_code=halt_error_code,
                    logical_publication_id=logical_publication_id,
                    payload_sha=payload_sha,
                    prior_sha=prior_sha,
                )
                db.execute(
                    "INSERT INTO cycle_receipt_events("
                    "receipt_id,cycle_id,cycle_ms,bar_cutoff_ms,generation_id,"
                    "source_publication_sha256,boundary_digest,recovery_identity_id,selection_id,"
                    "selection_generation,selection_canonical_sha256,approval_raw_sha256,"
                    "status,origin_strategy_id,origin_strategy_version,origin_spec_sha256,"
                    "origin_code_sha256,halt_classification,halt_error_code,"
                    "logical_publication_id,payload,payload_sha,prior_sha,sha"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        receipt_id,
                        cycle_id,
                        cycle_ms,
                        bar_cutoff_ms,
                        generation_id,
                        source_pub_sha,
                        boundary_digest,
                        recovery_identity_id,
                        selection_id,
                        selection_generation,
                        selection_canon_sha,
                        approval_raw_sha,
                        status,
                        origin_strategy_id,
                        origin_strategy_version,
                        origin_spec_sha,
                        origin_code_sha,
                        halt_classification,
                        halt_error_code,
                        logical_publication_id,
                        payload_json,
                        payload_sha,
                        prior_sha,
                        sha,
                    ),
                )
                if before_commit is not None:
                    before_commit()
                return json.loads(payload_json)
        except (JournalV2Error, SelectionError):
            raise
        except Exception as exc:
            raise JournalV2Error(
                "CYCLE_RECEIPT_PERSISTENCE_FAILED", f"{type(exc).__name__}: {exc}"
            ) from exc


class CycleReceiptReaderV2:
    """Independent read-only verifier for QUANT_CYCLE_RECEIPT_V2 append-only receipt stores."""

    def __init__(self, path: Path) -> None:
        self.path = _validate_private_journal_path(path, create=False)
        self._events: list[dict[str, Any]] = []

    def refresh(self) -> list[dict[str, Any]]:
        try:
            return self._refresh()
        except JournalV2Error:
            raise
        except (sqlite3.Error, ValueError, KeyError, OSError, TypeError) as exc:
            raise JournalV2Error("CYCLE_RECEIPT_INTEGRITY_FAILURE", type(exc).__name__) from exc

    def _refresh(self) -> list[dict[str, Any]]:
        _validate_private_journal_path(self.path, create=False)
        conn = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("BEGIN")
            _verify_cycle_receipt_schema(conn)
            events: list[dict[str, Any]] = []
            prev_seq = 0
            prev_sha: str | None = None
            for row in conn.execute("SELECT * FROM cycle_receipt_events ORDER BY seq ASC"):
                seq = int(row["seq"])
                payload = json.loads(row["payload"])
                payload_sha = canonical_sha256(payload)
                _require_v2(
                    seq == prev_seq + 1
                    and row["prior_sha"] == prev_sha
                    and payload_sha == row["payload_sha"],
                    "CYCLE_RECEIPT_CHAIN_CORRUPT",
                )
                expected_sha = _receipt_envelope_sha(
                    receipt_id=row["receipt_id"],
                    cycle_id=row["cycle_id"],
                    cycle_ms=int(row["cycle_ms"]),
                    bar_cutoff_ms=int(row["bar_cutoff_ms"]),
                    generation_id=row["generation_id"],
                    source_publication_sha256=row["source_publication_sha256"],
                    boundary_digest=row["boundary_digest"],
                    recovery_identity_id=row["recovery_identity_id"],
                    selection_id=row["selection_id"],
                    selection_generation=int(row["selection_generation"]),
                    selection_canonical_sha256=row["selection_canonical_sha256"],
                    approval_raw_sha256=row["approval_raw_sha256"],
                    status=row["status"],
                    origin_strategy_id=row["origin_strategy_id"],
                    origin_strategy_version=row["origin_strategy_version"],
                    origin_spec_sha256=row["origin_spec_sha256"],
                    origin_code_sha256=row["origin_code_sha256"],
                    halt_classification=row["halt_classification"],
                    halt_error_code=row["halt_error_code"],
                    logical_publication_id=row["logical_publication_id"],
                    payload_sha=payload_sha,
                    prior_sha=row["prior_sha"],
                )
                _require_v2(expected_sha == row["sha"], "CYCLE_RECEIPT_EVENT_DIGEST")
                _require_v2(
                    payload.get("schema") == CYCLE_RECEIPT_V2_SCHEMA
                    and payload.get("receipt_id") == row["receipt_id"]
                    and payload.get("cycle_id") == row["cycle_id"]
                    and payload.get("status") == row["status"]
                    and payload.get("recovery_identity_id") == row["recovery_identity_id"],
                    "CYCLE_RECEIPT_ROW_BINDING_MISMATCH",
                )
                try:
                    ver_boundary = cycle_boundary_from_dict(payload["boundary_identity"])
                    stored_rec = recovery_identity_from_dict(payload["recovery_identity"])
                    recomputed_rec = build_recovery_identity(
                        ver_boundary,
                        completed_steps=payload.get("completed_steps", ()),
                        pending_steps=payload.get("pending_steps", ()),
                    )
                except SelectionError as exc:
                    raise JournalV2Error(
                        "CYCLE_RECEIPT_RECOVERY_IDENTITY_TAMPERED", str(exc)
                    ) from exc
                _require_v2(
                    stored_rec == recomputed_rec
                    and stored_rec.recovery_identity_id == row["recovery_identity_id"],
                    "CYCLE_RECEIPT_RECOVERY_IDENTITY_TAMPERED",
                )
                if row["status"] in TERMINAL_COMPLETED_CYCLE_STATUSES:
                    fpa = payload.get("final_publication_approval")
                    _require_v2(
                        isinstance(fpa, Mapping) and fpa.get("approved") is True,
                        "CYCLE_RECEIPT_FINAL_APPROVAL_MISSING",
                    )
                prev_seq = seq
                prev_sha = row["sha"]
                events.append({**payload, "seq": seq, "sha256": prev_sha})
            self._events = events
            return copy.deepcopy(events)
        finally:
            conn.close()

    def events(self, *, cycle_id: str | None = None) -> list[dict[str, Any]]:
        self.refresh()
        if cycle_id is None:
            return copy.deepcopy(self._events)
        return copy.deepcopy([e for e in self._events if e["cycle_id"] == cycle_id])

    def latest_for_cycle(self, cycle_id: str) -> dict[str, Any] | None:
        ev = self.events(cycle_id=cycle_id)
        return ev[-1] if ev else None

    def latest_for_cycle_ms(self, cycle_ms: int) -> dict[str, Any] | None:
        self.refresh()
        matches = [e for e in self._events if e["boundary_identity"]["cycle_ms"] == cycle_ms]
        return copy.deepcopy(matches[-1]) if matches else None

    def latest_by_cycle(self) -> dict[str, dict[str, Any]]:
        self.refresh()
        by_cycle: dict[str, dict[str, Any]] = {}
        for ev in self._events:
            by_cycle[ev["cycle_id"]] = ev
        return copy.deepcopy(by_cycle)

    def latest_unresolved_cycle(self) -> dict[str, Any] | None:
        self.refresh()
        by_cycle: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for ev in self._events:
            cid = ev["cycle_id"]
            if cid not in by_cycle:
                order.append(cid)
            by_cycle[cid] = ev
        for cid in reversed(order):
            latest = by_cycle[cid]
            if latest["status"] in UNRESOLVED_CYCLE_STATUSES:
                return copy.deepcopy(latest)
        return None
