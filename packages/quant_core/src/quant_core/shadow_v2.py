"""Isolated L4 Forward Shadow execution lane for StrategyPluginV2.

Persists V2 shadow observations and restart-safe StrategyStateV2 into
prospective_scorecard.sqlite (app_id 0x51573253, DELETE journal mode) with
hard code-level isolation blocking SHADOW_ONLY / SHADOW_OBSERVATION strategies
from Layer 3 execution.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from quant_transport.budget import secure_database
from quant_transport.sqlite_util import open_readonly_sqlite, open_rw_sqlite

from .prospective_scorecard import _APP_ID as SCORECARD_APP_ID
from .prospective_scorecard import _DDL as SCORECARD_BASE_DDL
from .strategy_contracts import (
    PILOT_CHALLENGER,
    PILOT_PRIMARY,
    StrategyContractError,
    StrategyIdentity,
    StrategySpec,
    canonical_encode,
    canonical_sha256,
    require_contract,
    require_exact_int,
    require_sha256,
)
from .strategy_v2 import (
    CrossAssetFrameV2,
    PositionLifecycleView,
    StrategyDecisionV2,
    StrategyPluginV2,
    StrategySpecV2,
    StrategyStateV2,
    format_canonical_decimal,
    parse_strict_decimal,
    require_episode_id_v2,
)

SHADOW_OBSERVATIONS_TABLE = "shadow_v2_observations"
SHADOW_STATE_TABLE = "shadow_v2_state"
SHADOW_CYCLES_TABLE = "shadow_v2_cycles"
SHADOW_OBSERVATION_MODE = "SHADOW_OBSERVATION"

SHADOW_V2_DDL = (
    f"""CREATE TABLE IF NOT EXISTS {SHADOW_OBSERVATIONS_TABLE} (
        observation_id TEXT PRIMARY KEY,
        episode_id TEXT NOT NULL,
        revision INTEGER NOT NULL CHECK(revision >= 1),
        cycle_ms INTEGER NOT NULL CHECK(cycle_ms > 0),
        bar_cutoff_ms INTEGER NOT NULL CHECK(bar_cutoff_ms > 0 AND bar_cutoff_ms <= cycle_ms),
        symbol TEXT NOT NULL,
        strategy_id TEXT NOT NULL,
        strategy_version TEXT NOT NULL,
        spec_sha256 TEXT NOT NULL,
        artifact_sha256 TEXT,
        observation_mode TEXT NOT NULL CHECK(observation_mode = 'SHADOW_OBSERVATION'),
        decision_kind TEXT NOT NULL CHECK(decision_kind IN (
            'ENTRY_INTENT','EXIT_INTENT','MODIFY_STOP_INTENT','DEFER','NO_ACTION'
        )),
        direction TEXT CHECK(direction IS NULL OR direction IN ('LONG','SHORT')),
        entry_price TEXT,
        stop_price TEXT,
        tp_targets_json TEXT NOT NULL,
        exit_policy_json TEXT,
        execution_hint_json TEXT,
        filter_meta_json TEXT NOT NULL,
        batch_sync_count INTEGER NOT NULL CHECK(batch_sync_count >= 0),
        requested_risk_fraction TEXT,
        expiry_ms INTEGER,
        source_publication_sha256 TEXT NOT NULL,
        state_sha256 TEXT NOT NULL,
        payload_sha256 TEXT NOT NULL,
        outcome_status TEXT NOT NULL DEFAULT 'PENDING'
            CHECK(outcome_status IN ('PENDING','COMPLETED','EXPIRED','AMBIGUOUS')),
        completed_ms INTEGER,
        mfe_bps TEXT,
        mae_bps TEXT,
        hypothetical_net_return_bps TEXT,
        outcome_basis TEXT
    ) WITHOUT ROWID""",
    f"""CREATE INDEX IF NOT EXISTS idx_shadow_v2_episode_rev
        ON {SHADOW_OBSERVATIONS_TABLE}(strategy_id, strategy_version, spec_sha256, episode_id, revision DESC)""",
    f"""CREATE INDEX IF NOT EXISTS idx_shadow_v2_cycle
        ON {SHADOW_OBSERVATIONS_TABLE}(cycle_ms DESC, symbol)""",
    f"""CREATE TABLE IF NOT EXISTS {SHADOW_STATE_TABLE} (
        strategy_id TEXT NOT NULL,
        strategy_version TEXT NOT NULL,
        spec_sha256 TEXT NOT NULL,
        symbol TEXT NOT NULL,
        state_version INTEGER NOT NULL CHECK(state_version >= 1),
        updated_ms INTEGER NOT NULL CHECK(updated_ms >= 0),
        state_json TEXT NOT NULL,
        state_sha256 TEXT NOT NULL,
        PRIMARY KEY(strategy_id, strategy_version, spec_sha256, symbol)
    ) WITHOUT ROWID""",
    f"""CREATE TABLE IF NOT EXISTS {SHADOW_CYCLES_TABLE} (
        strategy_id TEXT NOT NULL,
        strategy_version TEXT NOT NULL,
        spec_sha256 TEXT NOT NULL,
        symbol TEXT NOT NULL,
        generation_id TEXT NOT NULL,
        bar_cutoff_ms INTEGER NOT NULL CHECK(bar_cutoff_ms > 0),
        cycle_ms INTEGER NOT NULL CHECK(cycle_ms >= bar_cutoff_ms),
        source_publication_sha256 TEXT NOT NULL,
        observation_id TEXT,
        PRIMARY KEY(
            strategy_id, strategy_version, spec_sha256, symbol,
            generation_id, bar_cutoff_ms, source_publication_sha256
        )
    ) WITHOUT ROWID""",
    f"""CREATE INDEX IF NOT EXISTS idx_shadow_v2_cycles_watermark
        ON {SHADOW_CYCLES_TABLE}(strategy_id, strategy_version, spec_sha256, symbol, bar_cutoff_ms DESC)""",
    f"""CREATE TRIGGER IF NOT EXISTS immutable_shadow_v2_obs
        BEFORE UPDATE OF observation_id,episode_id,revision,cycle_ms,bar_cutoff_ms,symbol,
            strategy_id,strategy_version,spec_sha256,artifact_sha256,observation_mode,
            decision_kind,direction,entry_price,stop_price,tp_targets_json,exit_policy_json,
            execution_hint_json,filter_meta_json,batch_sync_count,requested_risk_fraction,
            expiry_ms,source_publication_sha256,state_sha256,payload_sha256
        ON {SHADOW_OBSERVATIONS_TABLE}
        BEGIN SELECT RAISE(ABORT,'IMMUTABLE_SHADOW_OBSERVATION'); END""",
    f"""CREATE TRIGGER IF NOT EXISTS complete_once_shadow_v2_obs
        BEFORE UPDATE OF outcome_status,completed_ms,mfe_bps,mae_bps,
            hypothetical_net_return_bps,outcome_basis
        ON {SHADOW_OBSERVATIONS_TABLE}
        WHEN OLD.outcome_status <> 'PENDING' OR NEW.outcome_status = 'PENDING'
        BEGIN SELECT RAISE(ABORT,'SHADOW_OUTCOME_ALREADY_TERMINAL'); END""",
    f"""CREATE TRIGGER IF NOT EXISTS retain_shadow_v2_obs
        BEFORE DELETE ON {SHADOW_OBSERVATIONS_TABLE}
        BEGIN SELECT RAISE(ABORT,'IMMUTABLE_SHADOW_OBSERVATION'); END""",
)


class ShadowIsolationError(StrategyContractError):
    """Hard code-level guard error raised if SHADOW_ONLY/L4 attempts Layer 3 execution."""


def assert_layer3_eligible(
    subject: StrategySpecV2 | StrategySpec | StrategyIdentity | StrategyPluginV2,
    *,
    observation_mode: str | None = None,
) -> None:
    """Hard code-level guard blocking SHADOW_ONLY strategies and shadow lanes from Layer 3."""
    if isinstance(subject, StrategyPluginV2):
        spec = subject.spec_v2
        ceiling = spec.governance_ceiling
        mode = observation_mode or SHADOW_OBSERVATION_MODE
        label = f"{spec.strategy_id}@{spec.version}"
    elif isinstance(subject, (StrategySpecV2, StrategySpec)):
        ceiling = subject.governance_ceiling
        mode = observation_mode or SHADOW_OBSERVATION_MODE
        label = f"{subject.strategy_id}@{subject.version}"
    elif isinstance(subject, StrategyIdentity):
        ceiling = subject.governance_ceiling
        if observation_mode is not None and observation_mode != subject.observation_mode:
            raise ShadowIsolationError(
                "CONFLICTING_OBSERVATION_MODE_OVERRIDE",
                f"{subject.strategy_id}@{subject.strategy_version} immutable mode="
                f"{subject.observation_mode!r} cannot be overridden to {observation_mode!r}",
            )
        mode = subject.observation_mode
        label = f"{subject.strategy_id}@{subject.strategy_version}"
    else:
        raise ShadowIsolationError("UNKNOWN_STRATEGY_SUBJECT", type(subject).__name__)

    subject_id = subject.spec_v2.strategy_id if isinstance(subject, StrategyPluginV2) else subject.strategy_id
    if subject_id == PILOT_PRIMARY:
        raise ShadowIsolationError("PAPER_ONLY_BLOCKED_FROM_LAYER3", label)
    if ceiling == "SHADOW_ONLY" or subject_id == PILOT_CHALLENGER:
        raise ShadowIsolationError(
            "SHADOW_ONLY_BLOCKED_FROM_LAYER3",
            f"{label} has governance_ceiling=SHADOW_ONLY and cannot enter Layer 3",
        )
    if mode != "ELIGIBLE":
        raise ShadowIsolationError(
            "NON_ELIGIBLE_MODE_BLOCKED_FROM_LAYER3",
            f"{label} observation_mode={mode!r} cannot enter Layer 3",
        )


def compute_shadow_payload_sha256(row_fields: Mapping[str, Any]) -> str:
    """Canonical SHA-256 binding a shadow observation record against tampering."""
    body = {
        "observation_id": row_fields["observation_id"],
        "episode_id": row_fields["episode_id"],
        "revision": row_fields["revision"],
        "cycle_ms": row_fields["cycle_ms"],
        "bar_cutoff_ms": row_fields["bar_cutoff_ms"],
        "symbol": row_fields["symbol"],
        "strategy_id": row_fields["strategy_id"],
        "strategy_version": row_fields["strategy_version"],
        "spec_sha256": row_fields["spec_sha256"],
        "artifact_sha256": row_fields["artifact_sha256"],
        "observation_mode": row_fields["observation_mode"],
        "decision_kind": row_fields["decision_kind"],
        "direction": row_fields["direction"],
        "entry_price": row_fields["entry_price"],
        "stop_price": row_fields["stop_price"],
        "tp_targets_json": row_fields["tp_targets_json"],
        "exit_policy_json": row_fields["exit_policy_json"],
        "execution_hint_json": row_fields["execution_hint_json"],
        "filter_meta_json": row_fields["filter_meta_json"],
        "batch_sync_count": row_fields["batch_sync_count"],
        "requested_risk_fraction": row_fields["requested_risk_fraction"],
        "expiry_ms": row_fields["expiry_ms"],
        "source_publication_sha256": row_fields["source_publication_sha256"],
        "state_sha256": row_fields["state_sha256"],
    }
    return canonical_sha256(body)


@dataclass(frozen=True, slots=True)
class ShadowObservationRecord:
    """Immutable persisted L4 Shadow observation."""

    observation_id: str
    episode_id: str
    revision: int
    cycle_ms: int
    bar_cutoff_ms: int
    symbol: str
    strategy_id: str
    strategy_version: str
    spec_sha256: str
    artifact_sha256: str | None
    observation_mode: str
    decision_kind: str
    direction: str | None
    entry_price: str | None
    stop_price: str | None
    tp_targets: tuple[Mapping[str, Any], ...]
    exit_policy: Mapping[str, Any] | None
    execution_hint: Mapping[str, Any] | None
    filter_meta: Mapping[str, Any]
    batch_sync_count: int
    requested_risk_fraction: str | None
    expiry_ms: int | None
    source_publication_sha256: str
    state_sha256: str
    payload_sha256: str
    outcome_status: str = "PENDING"
    completed_ms: int | None = None
    mfe_bps: str | None = None
    mae_bps: str | None = None
    hypothetical_net_return_bps: str | None = None
    outcome_basis: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "observation_id": self.observation_id,
            "episode_id": self.episode_id,
            "revision": self.revision,
            "cycle_ms": self.cycle_ms,
            "bar_cutoff_ms": self.bar_cutoff_ms,
            "symbol": self.symbol,
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "spec_sha256": self.spec_sha256,
            "artifact_sha256": self.artifact_sha256,
            "observation_mode": self.observation_mode,
            "decision_kind": self.decision_kind,
            "direction": self.direction,
            "entry_price": self.entry_price,
            "stop_price": self.stop_price,
            "tp_targets": [dict(t) for t in self.tp_targets],
            "exit_policy": dict(self.exit_policy) if self.exit_policy is not None else None,
            "execution_hint": dict(self.execution_hint) if self.execution_hint is not None else None,
            "filter_meta": dict(self.filter_meta),
            "batch_sync_count": self.batch_sync_count,
            "requested_risk_fraction": self.requested_risk_fraction,
            "expiry_ms": self.expiry_ms,
            "source_publication_sha256": self.source_publication_sha256,
            "state_sha256": self.state_sha256,
            "payload_sha256": self.payload_sha256,
            "outcome_status": self.outcome_status,
            "completed_ms": self.completed_ms,
            "mfe_bps": self.mfe_bps,
            "mae_bps": self.mae_bps,
            "hypothetical_net_return_bps": self.hypothetical_net_return_bps,
            "outcome_basis": self.outcome_basis,
        }


class ShadowLaneV2:
    """Isolated L4 Forward Shadow runner writing strictly to prospective_scorecard.sqlite."""

    def __init__(self, scorecard_db: Path) -> None:
        self.path = Path(scorecard_db).absolute()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        secure_database(self.path)
        self._plugins: dict[str, StrategyPluginV2] = {}
        with self._write():
            pass

    @contextmanager
    def _write(self):
        with open_rw_sqlite(
            self.path,
            mode="rw",
            timeout=3,
            synchronous="FULL",
            foreign_keys=True,
            require_delete_journal=True,
            begin="IMMEDIATE",
            error_cls=ValueError,
            error_code="SHADOW_SCORECARD_JOURNAL",
        ) as db:
            identity = db.execute("PRAGMA application_id").fetchone()[0]
            if identity == 0 and db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None:
                for stmt in SCORECARD_BASE_DDL:
                    db.execute(stmt)
                db.execute(f"PRAGMA application_id={SCORECARD_APP_ID}")
            else:
                require_contract(identity == SCORECARD_APP_ID, "SCORECARD_IDENTITY_MISMATCH")
            for stmt in SHADOW_V2_DDL:
                db.execute(stmt)
            yield db

    @contextmanager
    def _read(self):
        with open_readonly_sqlite(
            self.path,
            app_id=SCORECARD_APP_ID,
            user_version=0,
            require_delete_journal=True,
            row_factory=sqlite3.Row,
        ) as db:
            yield db

    def register(self, plugin: StrategyPluginV2) -> StrategyIdentity:
        require_contract(isinstance(plugin, StrategyPluginV2), "INVALID_STRATEGY_PLUGIN_V2")
        spec = plugin.spec_v2
        identity = spec.identity(SHADOW_OBSERVATION_MODE)
        key = identity.journal_key
        require_contract(key not in self._plugins, "DUPLICATE_SHADOW_PLUGIN", key)
        self._plugins[key] = plugin
        return identity

    @property
    def registered_specs(self) -> tuple[StrategySpecV2, ...]:
        return tuple(p.spec_v2 for p in self._plugins.values())

    def submit_to_layer3(self, *args: Any, **kwargs: Any) -> None:
        """Hard isolation boundary: L4 Shadow lane is permanently blocked from Layer 3."""
        del args, kwargs
        raise ShadowIsolationError(
            "L4_SHADOW_CANNOT_SUBMIT_TO_LAYER3",
            "ShadowLaneV2 is strictly SHADOW_OBSERVATION and cannot submit orders to Layer 3",
        )

    def _load_state_from_db(
        self, db: sqlite3.Connection, spec: StrategySpecV2, symbol: str
    ) -> StrategyStateV2 | None:
        row = db.execute(
            f"""SELECT state_json, state_sha256 FROM {SHADOW_STATE_TABLE}
                WHERE strategy_id=? AND strategy_version=? AND spec_sha256=? AND symbol=?""",
            (spec.strategy_id, spec.version, spec.spec_sha256, symbol),
        ).fetchone()
        if row is None:
            return None
        return StrategyStateV2.from_json(row[0], expected_sha256=row[1])

    def load_state(self, spec: StrategySpecV2, symbol: str) -> StrategyStateV2 | None:
        with self._read() as db:
            return self._load_state_from_db(db, spec, symbol)

    @staticmethod
    def _record_from_row(data: Mapping[str, Any]) -> ShadowObservationRecord:
        require_contract(
            compute_shadow_payload_sha256(data) == data["payload_sha256"],
            "SHADOW_OBSERVATION_DIGEST_MISMATCH",
        )
        return ShadowObservationRecord(
            observation_id=data["observation_id"],
            episode_id=data["episode_id"],
            revision=data["revision"],
            cycle_ms=data["cycle_ms"],
            bar_cutoff_ms=data["bar_cutoff_ms"],
            symbol=data["symbol"],
            strategy_id=data["strategy_id"],
            strategy_version=data["strategy_version"],
            spec_sha256=data["spec_sha256"],
            artifact_sha256=data["artifact_sha256"],
            observation_mode=data["observation_mode"],
            decision_kind=data["decision_kind"],
            direction=data["direction"],
            entry_price=data["entry_price"],
            stop_price=data["stop_price"],
            tp_targets=tuple(json.loads(data["tp_targets_json"])),
            exit_policy=(
                json.loads(data["exit_policy_json"])
                if data["exit_policy_json"] is not None
                else None
            ),
            execution_hint=(
                json.loads(data["execution_hint_json"])
                if data["execution_hint_json"] is not None
                else None
            ),
            filter_meta=json.loads(data["filter_meta_json"]),
            batch_sync_count=data["batch_sync_count"],
            requested_risk_fraction=data["requested_risk_fraction"],
            expiry_ms=data["expiry_ms"],
            source_publication_sha256=data["source_publication_sha256"],
            state_sha256=data["state_sha256"],
            payload_sha256=data["payload_sha256"],
            outcome_status=data["outcome_status"],
            completed_ms=data["completed_ms"],
            mfe_bps=data["mfe_bps"],
            mae_bps=data["mae_bps"],
            hypothetical_net_return_bps=data["hypothetical_net_return_bps"],
            outcome_basis=data["outcome_basis"],
        )

    def _save_state(self, db: sqlite3.Connection, state: StrategyStateV2) -> None:
        db.execute(
            f"""INSERT INTO {SHADOW_STATE_TABLE}
                (strategy_id,strategy_version,spec_sha256,symbol,state_version,updated_ms,state_json,state_sha256)
                VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(strategy_id,strategy_version,spec_sha256,symbol) DO UPDATE SET
                    state_version=excluded.state_version,
                    updated_ms=excluded.updated_ms,
                    state_json=excluded.state_json,
                    state_sha256=excluded.state_sha256""",
            (
                state.strategy_id,
                state.strategy_version,
                state.spec_sha256,
                state.symbol,
                state.state_version,
                state.updated_ms,
                state.to_json(),
                state.state_sha256,
            ),
        )

    def run_cycle(
        self,
        frame: CrossAssetFrameV2,
        *,
        positions: Mapping[str, PositionLifecycleView] | None = None,
        persist_no_action: bool = False,
    ) -> tuple[ShadowObservationRecord, ...]:
        """Evaluate all registered V2 plugins causally and persist SHADOW_OBSERVATION records."""
        require_contract(isinstance(frame, CrossAssetFrameV2), "INVALID_CROSS_ASSET_FRAME_V2")
        pos_map = positions or {}
        for pos_sym, pos_view in pos_map.items():
            require_contract(
                isinstance(pos_view, PositionLifecycleView), "INVALID_POSITION_LIFECYCLE"
            )
            require_contract(pos_view.symbol == pos_sym, "POSITION_SYMBOL_MISMATCH")
            require_contract(pos_view.as_of_ms <= frame.cycle_ms, "FUTURE_POSITION_LIFECYCLE")

        emitted: list[ShadowObservationRecord] = []

        for plugin in self._plugins.values():
            spec = plugin.spec_v2
            reqs = spec.data_requirements
            for symbol in reqs.symbols:
                if symbol not in frame.symbols:
                    continue
                pos = pos_map.get(symbol)
                with self._write() as db:
                    db.row_factory = sqlite3.Row
                    # Durable cycle idempotency: exact same (identity, symbol, generation, cutoff, publication)
                    # returns the original observation without re-advancing state or revision.
                    existing_cycle = db.execute(
                        f"""SELECT observation_id FROM {SHADOW_CYCLES_TABLE}
                            WHERE strategy_id=? AND strategy_version=? AND spec_sha256=?
                              AND symbol=? AND generation_id=? AND bar_cutoff_ms=?
                              AND source_publication_sha256=?""",
                        (
                            spec.strategy_id,
                            spec.version,
                            spec.spec_sha256,
                            symbol,
                            frame.generation_id,
                            frame.bar_cutoff_ms,
                            frame.source_publication_sha256,
                        ),
                    ).fetchone()
                    if existing_cycle is not None:
                        obs_id = existing_cycle["observation_id"]
                        if obs_id is not None:
                            obs_row = db.execute(
                                f"SELECT * FROM {SHADOW_OBSERVATIONS_TABLE} WHERE observation_id=?",
                                (obs_id,),
                            ).fetchone()
                            if obs_row is not None:
                                emitted.append(self._record_from_row(dict(obs_row)))
                        continue

                    # Strict monotonic causal watermark: reject stale/out-of-order or same-bar conflicting replays.
                    wm = db.execute(
                        f"""SELECT max(bar_cutoff_ms) AS max_cutoff, max(cycle_ms) AS max_cycle
                            FROM {SHADOW_CYCLES_TABLE}
                            WHERE strategy_id=? AND strategy_version=? AND spec_sha256=? AND symbol=?""",
                        (spec.strategy_id, spec.version, spec.spec_sha256, symbol),
                    ).fetchone()
                    if wm is not None and wm["max_cutoff"] is not None:
                        require_contract(
                            frame.bar_cutoff_ms > int(wm["max_cutoff"])
                            and frame.cycle_ms >= int(wm["max_cycle"]),
                            "STALE_OR_OUT_OF_ORDER_FRAME",
                            f"{spec.strategy_id}:{symbol} cutoff={frame.bar_cutoff_ms}<=watermark={wm['max_cutoff']}",
                        )

                    prior_state = self._load_state_from_db(db, spec, symbol)
                    has_active_context = pos is not None or (
                        prior_state is not None
                        and bool(prior_state.payload.get("pending_confirmation"))
                    )
                    on_entry_clock = reqs.accepts_entry_time(frame.bar_cutoff_ms)
                    on_active_clock = has_active_context and reqs.accepts_active_position_time(
                        frame.bar_cutoff_ms
                    )
                    if not on_entry_clock and not on_active_clock:
                        continue

                    decision: StrategyDecisionV2 = plugin.evaluate_v2(
                        frame, symbol, state=prior_state, position=pos
                    )
                    require_contract(isinstance(decision, StrategyDecisionV2), "INVALID_DECISION_V2")
                    require_contract(decision.symbol == symbol, "DECISION_SYMBOL_MISMATCH")

                    next_state = (
                        decision.next_state
                        or prior_state
                        or plugin.initial_state(symbol, frame.cycle_ms)
                    )
                    require_contract(
                        isinstance(next_state, StrategyStateV2), "INVALID_NEXT_STATE_V2"
                    )
                    require_contract(
                        next_state.strategy_id == spec.strategy_id
                        and next_state.strategy_version == spec.version
                        and next_state.spec_sha256 == spec.spec_sha256
                        and next_state.symbol == symbol,
                        "NEXT_STATE_IDENTITY_MISMATCH",
                    )
                    require_contract(next_state.updated_ms <= frame.cycle_ms, "FUTURE_NEXT_STATE")
                    if prior_state is not None:
                        require_contract(
                            next_state.state_version >= prior_state.state_version
                            and next_state.updated_ms >= prior_state.updated_ms,
                            "NON_MONOTONIC_NEXT_STATE",
                        )

                    self._save_state(db, next_state)
                    if decision.decision_kind == "NO_ACTION" and not persist_no_action:
                        db.execute(
                            f"""INSERT INTO {SHADOW_CYCLES_TABLE}
                                (strategy_id,strategy_version,spec_sha256,symbol,
                                 generation_id,bar_cutoff_ms,cycle_ms,source_publication_sha256,observation_id)
                                VALUES (?,?,?,?,?,?,?,?,?)""",
                            (
                                spec.strategy_id,
                                spec.version,
                                spec.spec_sha256,
                                symbol,
                                frame.generation_id,
                                frame.bar_cutoff_ms,
                                frame.cycle_ms,
                                frame.source_publication_sha256,
                                None,
                            ),
                        )
                        continue

                    episode_id = decision.episode_id or (
                        f"shv2:{spec.strategy_id}:{symbol}:{frame.bar_cutoff_ms}"
                    )
                    require_episode_id_v2(episode_id)
                    last_rev = db.execute(
                        f"""SELECT max(revision) FROM {SHADOW_OBSERVATIONS_TABLE}
                            WHERE strategy_id=? AND strategy_version=? AND spec_sha256=? AND episode_id=?""",
                        (spec.strategy_id, spec.version, spec.spec_sha256, episode_id),
                    ).fetchone()[0]
                    revision = 1 if last_rev is None else int(last_rev) + 1
                    observation_id = canonical_sha256(
                        [
                            spec.strategy_id,
                            spec.version,
                            spec.spec_sha256,
                            episode_id,
                            revision,
                            frame.cycle_ms,
                            frame.source_publication_sha256,
                        ]
                    )
                    tp_json = canonical_encode([t.to_canonical_dict() for t in decision.tp_targets])
                    exit_json = (
                        canonical_encode(decision.exit_policy.to_canonical_dict())
                        if decision.exit_policy is not None
                        else None
                    )
                    exec_json = (
                        canonical_encode(decision.execution_hint.to_canonical_dict())
                        if decision.execution_hint is not None
                        else None
                    )
                    filter_json = canonical_encode(dict(decision.filter_meta))
                    row_fields: dict[str, Any] = {
                        "observation_id": observation_id,
                        "episode_id": episode_id,
                        "revision": revision,
                        "cycle_ms": frame.cycle_ms,
                        "bar_cutoff_ms": frame.bar_cutoff_ms,
                        "symbol": symbol,
                        "strategy_id": spec.strategy_id,
                        "strategy_version": spec.version,
                        "spec_sha256": spec.spec_sha256,
                        "artifact_sha256": spec.model_artifact_sha256,
                        "observation_mode": SHADOW_OBSERVATION_MODE,
                        "decision_kind": decision.decision_kind,
                        "direction": decision.direction,
                        "entry_price": format_canonical_decimal(decision.entry_price),
                        "stop_price": format_canonical_decimal(decision.stop_price),
                        "tp_targets_json": tp_json,
                        "exit_policy_json": exit_json,
                        "execution_hint_json": exec_json,
                        "filter_meta_json": filter_json,
                        "batch_sync_count": decision.batch_sync_count,
                        "requested_risk_fraction": format_canonical_decimal(
                            decision.requested_risk_fraction
                        ),
                        "expiry_ms": decision.expiry_ms,
                        "source_publication_sha256": frame.source_publication_sha256,
                        "state_sha256": next_state.state_sha256,
                    }
                    payload_sha = compute_shadow_payload_sha256(row_fields)
                    db.execute(
                        f"""INSERT INTO {SHADOW_OBSERVATIONS_TABLE} (
                            observation_id,episode_id,revision,cycle_ms,bar_cutoff_ms,symbol,
                            strategy_id,strategy_version,spec_sha256,artifact_sha256,observation_mode,
                            decision_kind,direction,entry_price,stop_price,tp_targets_json,
                            exit_policy_json,execution_hint_json,filter_meta_json,batch_sync_count,
                            requested_risk_fraction,expiry_ms,source_publication_sha256,state_sha256,
                            payload_sha256
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            row_fields["observation_id"],
                            row_fields["episode_id"],
                            row_fields["revision"],
                            row_fields["cycle_ms"],
                            row_fields["bar_cutoff_ms"],
                            row_fields["symbol"],
                            row_fields["strategy_id"],
                            row_fields["strategy_version"],
                            row_fields["spec_sha256"],
                            row_fields["artifact_sha256"],
                            row_fields["observation_mode"],
                            row_fields["decision_kind"],
                            row_fields["direction"],
                            row_fields["entry_price"],
                            row_fields["stop_price"],
                            row_fields["tp_targets_json"],
                            row_fields["exit_policy_json"],
                            row_fields["execution_hint_json"],
                            row_fields["filter_meta_json"],
                            row_fields["batch_sync_count"],
                            row_fields["requested_risk_fraction"],
                            row_fields["expiry_ms"],
                            row_fields["source_publication_sha256"],
                            row_fields["state_sha256"],
                            payload_sha,
                        ),
                    )
                    db.execute(
                        f"""INSERT INTO {SHADOW_CYCLES_TABLE}
                            (strategy_id,strategy_version,spec_sha256,symbol,
                             generation_id,bar_cutoff_ms,cycle_ms,source_publication_sha256,observation_id)
                            VALUES (?,?,?,?,?,?,?,?,?)""",
                        (
                            spec.strategy_id,
                            spec.version,
                            spec.spec_sha256,
                            symbol,
                            frame.generation_id,
                            frame.bar_cutoff_ms,
                            frame.cycle_ms,
                            frame.source_publication_sha256,
                            observation_id,
                        ),
                    )
                    emitted.append(
                        ShadowObservationRecord(
                            observation_id=observation_id,
                            episode_id=episode_id,
                            revision=revision,
                            cycle_ms=frame.cycle_ms,
                            bar_cutoff_ms=frame.bar_cutoff_ms,
                            symbol=symbol,
                            strategy_id=spec.strategy_id,
                            strategy_version=spec.version,
                            spec_sha256=spec.spec_sha256,
                            artifact_sha256=spec.model_artifact_sha256,
                            observation_mode=SHADOW_OBSERVATION_MODE,
                            decision_kind=decision.decision_kind,
                            direction=decision.direction,
                            entry_price=row_fields["entry_price"],
                            stop_price=row_fields["stop_price"],
                            tp_targets=tuple(t.to_canonical_dict() for t in decision.tp_targets),
                            exit_policy=(
                                decision.exit_policy.to_canonical_dict()
                                if decision.exit_policy is not None
                                else None
                            ),
                            execution_hint=(
                                decision.execution_hint.to_canonical_dict()
                                if decision.execution_hint is not None
                                else None
                            ),
                            filter_meta=dict(decision.filter_meta),
                            batch_sync_count=decision.batch_sync_count,
                            requested_risk_fraction=row_fields["requested_risk_fraction"],
                            expiry_ms=decision.expiry_ms,
                            source_publication_sha256=frame.source_publication_sha256,
                            state_sha256=next_state.state_sha256,
                            payload_sha256=payload_sha,
                        )
                    )
        return tuple(emitted)

    def complete_observation(
        self,
        observation_id: str,
        *,
        outcome_status: str,
        completed_ms: int,
        outcome_basis: str,
        mfe_bps: Decimal | str | None = None,
        mae_bps: Decimal | str | None = None,
        hypothetical_net_return_bps: Decimal | str | None = None,
    ) -> bool:
        """Transition a PENDING shadow observation to its terminal causal outcome once."""
        require_sha256(observation_id, "observation_id")
        require_contract(outcome_status in ("COMPLETED", "EXPIRED", "AMBIGUOUS"), "INVALID_OUTCOME_STATUS")
        require_exact_int(completed_ms, "completed_ms", minimum=1)
        require_contract(type(outcome_basis) is str and bool(outcome_basis.strip()), "INVALID_OUTCOME_BASIS")
        mfe = parse_strict_decimal(mfe_bps, "mfe_bps", allow_none=True, nonnegative=True)
        mae = parse_strict_decimal(mae_bps, "mae_bps", allow_none=True)
        if mae is not None:
            require_contract(mae <= Decimal(0), "MAE_MUST_BE_NONPOSITIVE")
        net = parse_strict_decimal(
            hypothetical_net_return_bps, "hypothetical_net_return_bps", allow_none=True
        )
        with self._write() as db:
            row = db.execute(
                f"SELECT cycle_ms, outcome_status FROM {SHADOW_OBSERVATIONS_TABLE} WHERE observation_id=?",
                (observation_id,),
            ).fetchone()
            require_contract(row is not None, "SHADOW_OBSERVATION_UNKNOWN")
            require_contract(completed_ms > row[0], "SHADOW_OUTCOME_CAUSAL_ORDER")
            require_contract(row[1] == "PENDING", "SHADOW_OUTCOME_ALREADY_TERMINAL")
            db.execute(
                f"""UPDATE {SHADOW_OBSERVATIONS_TABLE}
                    SET outcome_status=?, completed_ms=?, mfe_bps=?, mae_bps=?,
                        hypothetical_net_return_bps=?, outcome_basis=?
                    WHERE observation_id=?""",
                (
                    outcome_status,
                    completed_ms,
                    format_canonical_decimal(mfe),
                    format_canonical_decimal(mae),
                    format_canonical_decimal(net),
                    outcome_basis,
                    observation_id,
                ),
            )
            return True

    def list_observations(
        self,
        *,
        symbol: str | None = None,
        strategy_id: str | None = None,
        limit: int = 100,
    ) -> tuple[ShadowObservationRecord, ...]:
        require_exact_int(limit, "limit", minimum=1, maximum=1000)
        with self._read() as db:
            rows = db.execute(
                f"""SELECT * FROM {SHADOW_OBSERVATIONS_TABLE}
                    WHERE (? IS NULL OR symbol=?) AND (? IS NULL OR strategy_id=?)
                    ORDER BY cycle_ms DESC, revision DESC LIMIT ?""",
                (symbol, symbol, strategy_id, strategy_id, limit),
            ).fetchall()
        results: list[ShadowObservationRecord] = []
        for row in rows:
            data = dict(row)
            require_contract(
                compute_shadow_payload_sha256(data) == data["payload_sha256"],
                "SHADOW_OBSERVATION_DIGEST_MISMATCH",
            )
            results.append(
                ShadowObservationRecord(
                    observation_id=data["observation_id"],
                    episode_id=data["episode_id"],
                    revision=data["revision"],
                    cycle_ms=data["cycle_ms"],
                    bar_cutoff_ms=data["bar_cutoff_ms"],
                    symbol=data["symbol"],
                    strategy_id=data["strategy_id"],
                    strategy_version=data["strategy_version"],
                    spec_sha256=data["spec_sha256"],
                    artifact_sha256=data["artifact_sha256"],
                    observation_mode=data["observation_mode"],
                    decision_kind=data["decision_kind"],
                    direction=data["direction"],
                    entry_price=data["entry_price"],
                    stop_price=data["stop_price"],
                    tp_targets=tuple(json.loads(data["tp_targets_json"])),
                    exit_policy=(
                        json.loads(data["exit_policy_json"])
                        if data["exit_policy_json"] is not None
                        else None
                    ),
                    execution_hint=(
                        json.loads(data["execution_hint_json"])
                        if data["execution_hint_json"] is not None
                        else None
                    ),
                    filter_meta=json.loads(data["filter_meta_json"]),
                    batch_sync_count=data["batch_sync_count"],
                    requested_risk_fraction=data["requested_risk_fraction"],
                    expiry_ms=data["expiry_ms"],
                    source_publication_sha256=data["source_publication_sha256"],
                    state_sha256=data["state_sha256"],
                    payload_sha256=data["payload_sha256"],
                    outcome_status=data["outcome_status"],
                    completed_ms=data["completed_ms"],
                    mfe_bps=data["mfe_bps"],
                    mae_bps=data["mae_bps"],
                    hypothetical_net_return_bps=data["hypothetical_net_return_bps"],
                    outcome_basis=data["outcome_basis"],
                )
            )
        return tuple(results)
