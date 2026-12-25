"""Isolated L4 Forward Shadow execution lane for StrategyPluginV2.

Persists V2 shadow observations and restart-safe StrategyStateV2 into
prospective_scorecard.sqlite (app_id 0x51573253, DELETE journal mode) with
hard code-level isolation blocking SHADOW_ONLY / SHADOW_OBSERVATION strategies
from Layer 3 execution.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any

from quant_transport.budget import secure_database
from quant_transport.sqlite_util import open_readonly_sqlite, open_rw_sqlite

from .execution_kernel import (
    NS_PER_MS,
    ZERO,
    EffectiveFilterSpec,
    ExecutionSafetyEngine,
    ExecutionSinkKind,
    resolve_effective_filter,
)
from .manifest_loader import DEFAULT_SHADOW_CAPITAL_TIERS, LoadedPortfolioPlugin
from .portfolio_rebalancer import (
    DEFAULT_REBALANCE_IMPACT_BPS,
    PortfolioRebalancer,
    build_portfolio_safety_config,
    load_ledger_from_jsonl_text,
    serialize_ledger_to_jsonl,
    sync_engine_event_counter,
)
from .portfolio_v2 import (
    PORTFOLIO_STATE_SYMBOL,
    CandidateManifestV2,
    PortfolioPluginV2,
    PortfolioTargetDecisionV2,
)
from .prospective_scorecard import _APP_ID as SCORECARD_APP_ID
from .prospective_scorecard import _DDL as SCORECARD_BASE_DDL
from .strategy_contracts import (
    DAY_MS,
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

PORTFOLIO_SHADOW_CYCLES_TABLE = "shadow_v4_portfolio_cycles"
PORTFOLIO_SHADOW_TIERS_TABLE = "shadow_v4_tier_snapshots"
PORTFOLIO_SHADOW_STATE_TABLE = "shadow_v4_state"
PORTFOLIO_SHADOW_SUPPRESSED_TABLE = "shadow_v4_suppressed_events"
DEFAULT_SHADOW_CAPITAL_TIERS_USDT = DEFAULT_SHADOW_CAPITAL_TIERS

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

PORTFOLIO_SHADOW_V4_DDL = (
    f"""CREATE TABLE IF NOT EXISTS {PORTFOLIO_SHADOW_CYCLES_TABLE} (
        observation_id TEXT PRIMARY KEY,
        strategy_id TEXT NOT NULL,
        strategy_version TEXT NOT NULL,
        spec_sha256 TEXT NOT NULL,
        artifact_sha256 TEXT NOT NULL,
        generation_id TEXT NOT NULL,
        cycle_ms INTEGER NOT NULL CHECK(cycle_ms > 0),
        bar_cutoff_ms INTEGER NOT NULL CHECK(bar_cutoff_ms > 0 AND bar_cutoff_ms <= cycle_ms),
        utc_day INTEGER NOT NULL CHECK(utc_day >= 0),
        observation_mode TEXT NOT NULL CHECK(observation_mode = 'SHADOW_OBSERVATION'),
        target_weights_json TEXT NOT NULL,
        catastrophe_stops_json TEXT NOT NULL,
        gross_leverage TEXT NOT NULL,
        decision_sha256 TEXT NOT NULL,
        state_sha256 TEXT NOT NULL,
        source_publication_sha256 TEXT NOT NULL,
        payload_sha256 TEXT NOT NULL,
        UNIQUE(
            strategy_id, strategy_version, spec_sha256,
            generation_id, bar_cutoff_ms, source_publication_sha256
        )
    ) WITHOUT ROWID""",
    f"""CREATE INDEX IF NOT EXISTS idx_shadow_v4_cycles_watermark
        ON {PORTFOLIO_SHADOW_CYCLES_TABLE}(strategy_id, strategy_version, spec_sha256, bar_cutoff_ms DESC)""",
    f"""CREATE TABLE IF NOT EXISTS {PORTFOLIO_SHADOW_TIERS_TABLE} (
        strategy_id TEXT NOT NULL,
        strategy_version TEXT NOT NULL,
        spec_sha256 TEXT NOT NULL,
        artifact_sha256 TEXT NOT NULL,
        tier_usdt TEXT NOT NULL,
        cycle_ms INTEGER NOT NULL CHECK(cycle_ms > 0),
        bar_cutoff_ms INTEGER NOT NULL CHECK(bar_cutoff_ms > 0 AND bar_cutoff_ms <= cycle_ms),
        utc_day INTEGER NOT NULL CHECK(utc_day >= 0),
        observation_id TEXT NOT NULL,
        initial_equity_usdt TEXT NOT NULL,
        equity_before_usdt TEXT NOT NULL,
        equity_after_usdt TEXT NOT NULL,
        cash_usdt TEXT NOT NULL,
        fees_usdt TEXT NOT NULL,
        cumulative_fees_usdt TEXT NOT NULL,
        slippage_usdt TEXT NOT NULL,
        cumulative_slippage_usdt TEXT NOT NULL,
        funding_usdt TEXT NOT NULL,
        cumulative_funding_usdt TEXT NOT NULL,
        turnover_usdt TEXT NOT NULL,
        orders_executed_count INTEGER NOT NULL CHECK(orders_executed_count >= 0),
        suppressed_count INTEGER NOT NULL CHECK(suppressed_count >= 0),
        suppressed_by_symbol_json TEXT NOT NULL,
        suppressed_notional_usdt TEXT NOT NULL,
        positions_json TEXT NOT NULL,
        target_weights_json TEXT NOT NULL,
        realized_weights_json TEXT NOT NULL,
        gross_leverage TEXT NOT NULL,
        decision_sha256 TEXT NOT NULL,
        state_sha256 TEXT NOT NULL,
        payload_sha256 TEXT NOT NULL,
        PRIMARY KEY(strategy_id, strategy_version, spec_sha256, tier_usdt, cycle_ms)
    ) WITHOUT ROWID""",
    f"""CREATE INDEX IF NOT EXISTS idx_shadow_v4_tiers_day
        ON {PORTFOLIO_SHADOW_TIERS_TABLE}(strategy_id, utc_day DESC, tier_usdt)""",
    f"""CREATE TABLE IF NOT EXISTS {PORTFOLIO_SHADOW_STATE_TABLE} (
        strategy_id TEXT NOT NULL,
        strategy_version TEXT NOT NULL,
        spec_sha256 TEXT NOT NULL,
        tier_key TEXT NOT NULL,
        state_version INTEGER NOT NULL CHECK(state_version >= 1),
        updated_ms INTEGER NOT NULL CHECK(updated_ms >= 0),
        state_json TEXT NOT NULL,
        state_sha256 TEXT NOT NULL,
        rebalancer_checkpoint_json TEXT,
        ledger_jsonl TEXT,
        PRIMARY KEY(strategy_id, strategy_version, spec_sha256, tier_key)
    ) WITHOUT ROWID""",
    f"""CREATE TABLE IF NOT EXISTS {PORTFOLIO_SHADOW_SUPPRESSED_TABLE} (
        event_id TEXT PRIMARY KEY,
        strategy_id TEXT NOT NULL,
        strategy_version TEXT NOT NULL,
        spec_sha256 TEXT NOT NULL,
        tier_usdt TEXT NOT NULL,
        cycle_ms INTEGER NOT NULL CHECK(cycle_ms > 0),
        utc_day INTEGER NOT NULL CHECK(utc_day >= 0),
        symbol TEXT NOT NULL,
        target_weight TEXT NOT NULL,
        raw_qty TEXT NOT NULL,
        floored_qty TEXT NOT NULL,
        raw_notional_usdt TEXT NOT NULL,
        floored_notional_usdt TEXT NOT NULL,
        min_notional_floor_usdt TEXT NOT NULL,
        min_notional_buffer TEXT NOT NULL,
        reason TEXT NOT NULL,
        action TEXT NOT NULL
    ) WITHOUT ROWID""",
    f"""CREATE INDEX IF NOT EXISTS idx_shadow_v4_suppressed_day
        ON {PORTFOLIO_SHADOW_SUPPRESSED_TABLE}(strategy_id, tier_usdt, utc_day DESC, symbol)""",
    f"""CREATE TRIGGER IF NOT EXISTS immutable_shadow_v4_cycles
        BEFORE UPDATE ON {PORTFOLIO_SHADOW_CYCLES_TABLE}
        BEGIN SELECT RAISE(ABORT,'IMMUTABLE_SHADOW_OBSERVATION'); END""",
    f"""CREATE TRIGGER IF NOT EXISTS retain_shadow_v4_cycles
        BEFORE DELETE ON {PORTFOLIO_SHADOW_CYCLES_TABLE}
        BEGIN SELECT RAISE(ABORT,'IMMUTABLE_SHADOW_OBSERVATION'); END""",
    f"""CREATE TRIGGER IF NOT EXISTS immutable_shadow_v4_tiers
        BEFORE UPDATE ON {PORTFOLIO_SHADOW_TIERS_TABLE}
        BEGIN SELECT RAISE(ABORT,'IMMUTABLE_SHADOW_OBSERVATION'); END""",
    f"""CREATE TRIGGER IF NOT EXISTS retain_shadow_v4_tiers
        BEFORE DELETE ON {PORTFOLIO_SHADOW_TIERS_TABLE}
        BEGIN SELECT RAISE(ABORT,'IMMUTABLE_SHADOW_OBSERVATION'); END""",
)


class ShadowIsolationError(StrategyContractError):
    """Hard code-level guard error raised if SHADOW_ONLY/L4 attempts Layer 3 execution."""


def assert_layer3_eligible(
    subject: (
        StrategySpecV2
        | StrategySpec
        | StrategyIdentity
        | StrategyPluginV2
        | CandidateManifestV2
        | PortfolioPluginV2
    ),
    *,
    observation_mode: str | None = None,
) -> None:
    """Hard code-level guard blocking SHADOW_ONLY strategies and shadow lanes from Layer 3."""
    if isinstance(subject, PortfolioPluginV2):
        manifest = subject.manifest_v2
        ceiling = manifest.governance_ceiling
        mode = observation_mode or SHADOW_OBSERVATION_MODE
        label = f"{manifest.strategy_id}@{manifest.strategy_version}"
        subject_id = manifest.strategy_id
    elif isinstance(subject, CandidateManifestV2):
        ceiling = subject.governance_ceiling
        mode = observation_mode or SHADOW_OBSERVATION_MODE
        label = f"{subject.strategy_id}@{subject.strategy_version}"
        subject_id = subject.strategy_id
    elif isinstance(subject, StrategyPluginV2):
        spec = subject.spec_v2
        ceiling = spec.governance_ceiling
        mode = observation_mode or SHADOW_OBSERVATION_MODE
        label = f"{spec.strategy_id}@{spec.version}"
        subject_id = spec.strategy_id
    elif isinstance(subject, (StrategySpecV2, StrategySpec)):
        ceiling = subject.governance_ceiling
        mode = observation_mode or SHADOW_OBSERVATION_MODE
        label = f"{subject.strategy_id}@{subject.version}"
        subject_id = subject.strategy_id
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
        subject_id = subject.strategy_id
    else:
        raise ShadowIsolationError("UNKNOWN_STRATEGY_SUBJECT", type(subject).__name__)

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


# ---------------------------------------------------------------------------
# Additive ABI-V4 Parallel Multi-Tier Portfolio Shadow Lane ($500/$1k/$2k/$5k)
# ---------------------------------------------------------------------------


def compute_portfolio_cycle_payload_sha256(row_fields: Mapping[str, Any]) -> str:
    """Canonical SHA-256 binding a shadow_v4_portfolio_cycles record against tampering."""
    body = {
        "observation_id": row_fields["observation_id"],
        "strategy_id": row_fields["strategy_id"],
        "strategy_version": row_fields["strategy_version"],
        "spec_sha256": row_fields["spec_sha256"],
        "artifact_sha256": row_fields["artifact_sha256"],
        "generation_id": row_fields["generation_id"],
        "cycle_ms": row_fields["cycle_ms"],
        "bar_cutoff_ms": row_fields["bar_cutoff_ms"],
        "utc_day": row_fields["utc_day"],
        "observation_mode": row_fields["observation_mode"],
        "target_weights_json": row_fields["target_weights_json"],
        "catastrophe_stops_json": row_fields["catastrophe_stops_json"],
        "gross_leverage": row_fields["gross_leverage"],
        "decision_sha256": row_fields["decision_sha256"],
        "state_sha256": row_fields["state_sha256"],
        "source_publication_sha256": row_fields["source_publication_sha256"],
    }
    return canonical_sha256(body)


def compute_tier_snapshot_payload_sha256(row_fields: Mapping[str, Any]) -> str:
    """Canonical SHA-256 binding a shadow_v4_tier_snapshots record against tampering."""
    body = {
        "strategy_id": row_fields["strategy_id"],
        "strategy_version": row_fields["strategy_version"],
        "spec_sha256": row_fields["spec_sha256"],
        "artifact_sha256": row_fields["artifact_sha256"],
        "tier_usdt": row_fields["tier_usdt"],
        "cycle_ms": row_fields["cycle_ms"],
        "bar_cutoff_ms": row_fields["bar_cutoff_ms"],
        "utc_day": row_fields["utc_day"],
        "observation_id": row_fields["observation_id"],
        "initial_equity_usdt": row_fields["initial_equity_usdt"],
        "equity_before_usdt": row_fields["equity_before_usdt"],
        "equity_after_usdt": row_fields["equity_after_usdt"],
        "cash_usdt": row_fields["cash_usdt"],
        "fees_usdt": row_fields["fees_usdt"],
        "cumulative_fees_usdt": row_fields["cumulative_fees_usdt"],
        "slippage_usdt": row_fields["slippage_usdt"],
        "cumulative_slippage_usdt": row_fields["cumulative_slippage_usdt"],
        "funding_usdt": row_fields["funding_usdt"],
        "cumulative_funding_usdt": row_fields["cumulative_funding_usdt"],
        "turnover_usdt": row_fields["turnover_usdt"],
        "orders_executed_count": row_fields["orders_executed_count"],
        "suppressed_count": row_fields["suppressed_count"],
        "suppressed_by_symbol_json": row_fields["suppressed_by_symbol_json"],
        "suppressed_notional_usdt": row_fields["suppressed_notional_usdt"],
        "positions_json": row_fields["positions_json"],
        "target_weights_json": row_fields["target_weights_json"],
        "realized_weights_json": row_fields["realized_weights_json"],
        "gross_leverage": row_fields["gross_leverage"],
        "decision_sha256": row_fields["decision_sha256"],
        "state_sha256": row_fields["state_sha256"],
    }
    return canonical_sha256(body)


@dataclass(frozen=True, slots=True)
class PortfolioTierSnapshotRecord:
    """Immutable persisted snapshot of one virtual capital tier on one shadow cycle."""

    strategy_id: str
    strategy_version: str
    spec_sha256: str
    artifact_sha256: str
    tier_usdt: str
    cycle_ms: int
    bar_cutoff_ms: int
    utc_day: int
    observation_id: str
    initial_equity_usdt: str
    equity_before_usdt: str
    equity_after_usdt: str
    cash_usdt: str
    fees_usdt: str
    cumulative_fees_usdt: str
    slippage_usdt: str
    cumulative_slippage_usdt: str
    funding_usdt: str
    cumulative_funding_usdt: str
    turnover_usdt: str
    orders_executed_count: int
    suppressed_count: int
    suppressed_by_symbol: Mapping[str, int]
    suppressed_notional_usdt: str
    positions: Mapping[str, str]
    target_weights: Mapping[str, str]
    realized_weights: Mapping[str, str]
    gross_leverage: str
    decision_sha256: str
    state_sha256: str
    payload_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "spec_sha256": self.spec_sha256,
            "artifact_sha256": self.artifact_sha256,
            "tier_usdt": self.tier_usdt,
            "cycle_ms": self.cycle_ms,
            "bar_cutoff_ms": self.bar_cutoff_ms,
            "utc_day": self.utc_day,
            "observation_id": self.observation_id,
            "initial_equity_usdt": self.initial_equity_usdt,
            "equity_before_usdt": self.equity_before_usdt,
            "equity_after_usdt": self.equity_after_usdt,
            "cash_usdt": self.cash_usdt,
            "fees_usdt": self.fees_usdt,
            "cumulative_fees_usdt": self.cumulative_fees_usdt,
            "slippage_usdt": self.slippage_usdt,
            "cumulative_slippage_usdt": self.cumulative_slippage_usdt,
            "funding_usdt": self.funding_usdt,
            "cumulative_funding_usdt": self.cumulative_funding_usdt,
            "turnover_usdt": self.turnover_usdt,
            "orders_executed_count": self.orders_executed_count,
            "suppressed_count": self.suppressed_count,
            "suppressed_by_symbol": dict(self.suppressed_by_symbol),
            "suppressed_notional_usdt": self.suppressed_notional_usdt,
            "positions": dict(self.positions),
            "target_weights": dict(self.target_weights),
            "realized_weights": dict(self.realized_weights),
            "gross_leverage": self.gross_leverage,
            "decision_sha256": self.decision_sha256,
            "state_sha256": self.state_sha256,
            "payload_sha256": self.payload_sha256,
        }


@dataclass(frozen=True, slots=True)
class PortfolioShadowCycleRecord:
    """Immutable persisted ABI-V4 portfolio shadow cycle across all virtual capital tiers."""

    observation_id: str
    strategy_id: str
    strategy_version: str
    spec_sha256: str
    artifact_sha256: str
    generation_id: str
    cycle_ms: int
    bar_cutoff_ms: int
    utc_day: int
    observation_mode: str
    target_weights: Mapping[str, str]
    catastrophe_stops: Mapping[str, str]
    gross_leverage: str
    decision_sha256: str
    state_sha256: str
    source_publication_sha256: str
    payload_sha256: str
    tier_snapshots: Mapping[str, PortfolioTierSnapshotRecord]

    def to_dict(self) -> dict[str, Any]:
        return {
            "observation_id": self.observation_id,
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "spec_sha256": self.spec_sha256,
            "artifact_sha256": self.artifact_sha256,
            "generation_id": self.generation_id,
            "cycle_ms": self.cycle_ms,
            "bar_cutoff_ms": self.bar_cutoff_ms,
            "utc_day": self.utc_day,
            "observation_mode": self.observation_mode,
            "target_weights": dict(self.target_weights),
            "catastrophe_stops": dict(self.catastrophe_stops),
            "gross_leverage": self.gross_leverage,
            "decision_sha256": self.decision_sha256,
            "state_sha256": self.state_sha256,
            "source_publication_sha256": self.source_publication_sha256,
            "payload_sha256": self.payload_sha256,
            "tier_snapshots": {
                k: v.to_dict() for k, v in sorted(self.tier_snapshots.items())
            },
        }


class PortfolioShadowLaneV2:
    """Parallel multi-tier ABI-V4 Shadow runner ($500 / $1,000 / $2,000 / $5,000) in scorecard SQLite.

    All capital tiers evaluate the IDENTICAL CrossAssetFrameV2 and PortfolioTargetDecisionV2
    from each registered PortfolioPluginV2, executing independently on isolated SHADOW_SIM
    PortfolioRebalancer engines so lot-floor & min_notional gaps are measured truthfully.
    """

    def __init__(
        self,
        scorecard_db: Path,
        *,
        capital_tiers_usdt: Sequence[Decimal | str | int] = DEFAULT_SHADOW_CAPITAL_TIERS_USDT,
        filter_resolver: Callable[[str, int], EffectiveFilterSpec | None] | None = None,
        impact_bps: Decimal = DEFAULT_REBALANCE_IMPACT_BPS,
    ) -> None:
        self.path = Path(scorecard_db).absolute()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        secure_database(self.path)
        parsed_tiers: list[Decimal] = []
        for raw in capital_tiers_usdt:
            d = parse_strict_decimal(raw, "capital_tiers_usdt", positive=True)
            assert d is not None
            parsed_tiers.append(d)
        require_contract(len(parsed_tiers) > 0, "EMPTY_SHADOW_CAPITAL_TIERS")
        self.capital_tiers_usdt: tuple[Decimal, ...] = tuple(sorted(set(parsed_tiers)))
        self.filter_resolver = filter_resolver or resolve_effective_filter
        self.impact_bps = parse_strict_decimal(impact_bps, "impact_bps", nonnegative=True)
        assert self.impact_bps is not None
        self._plugins: dict[str, tuple[CandidateManifestV2, PortfolioPluginV2]] = {}
        self._tier_rebalancers: dict[tuple[str, str], PortfolioRebalancer] = {}
        self._cum_slippage: dict[tuple[str, str], Decimal] = {}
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
            for stmt in PORTFOLIO_SHADOW_V4_DDL:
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

    @staticmethod
    def _plugin_key(manifest: CandidateManifestV2) -> str:
        return f"{manifest.strategy_id}@{manifest.strategy_version}:{manifest.spec_sha256}"

    def register(self, loaded: LoadedPortfolioPlugin | PortfolioPluginV2) -> CandidateManifestV2:
        if isinstance(loaded, LoadedPortfolioPlugin):
            manifest = loaded.manifest
            plugin = loaded.plugin
        else:
            require_contract(isinstance(loaded, PortfolioPluginV2), "INVALID_PORTFOLIO_PLUGIN_V2")
            manifest = loaded.manifest_v2
            plugin = loaded
        key = self._plugin_key(manifest)
        require_contract(key not in self._plugins, "DUPLICATE_PORTFOLIO_SHADOW_PLUGIN", key)
        self._plugins[key] = (manifest, plugin)
        return manifest

    @property
    def registered_manifests(self) -> tuple[CandidateManifestV2, ...]:
        return tuple(m for m, _ in self._plugins.values())

    def submit_to_layer3(self, *args: Any, **kwargs: Any) -> None:
        """Hard isolation boundary: L4 Portfolio Shadow lane is permanently blocked from Layer 3."""
        del args, kwargs
        raise ShadowIsolationError(
            "L4_SHADOW_CANNOT_SUBMIT_TO_LAYER3",
            "PortfolioShadowLaneV2 is strictly SHADOW_OBSERVATION and cannot submit to Layer 3",
        )

    def _load_signal_state(
        self, db: sqlite3.Connection, manifest: CandidateManifestV2
    ) -> StrategyStateV2 | None:
        row = db.execute(
            f"""SELECT state_json, state_sha256 FROM {PORTFOLIO_SHADOW_STATE_TABLE}
                WHERE strategy_id=? AND strategy_version=? AND spec_sha256=? AND tier_key='SIGNAL'""",
            (manifest.strategy_id, manifest.strategy_version, manifest.spec_sha256),
        ).fetchone()
        if row is None:
            return None
        state = StrategyStateV2.from_json(row["state_json"], expected_sha256=row["state_sha256"])
        require_contract(state.symbol == PORTFOLIO_STATE_SYMBOL, "PORTFOLIO_STATE_SYMBOL_MISMATCH")
        return state

    def _get_or_restore_tier_rebalancer(
        self,
        db: sqlite3.Connection,
        *,
        manifest: CandidateManifestV2,
        plugin: PortfolioPluginV2,
        tier_usdt: Decimal,
        cycle_ms: int,
    ) -> PortfolioRebalancer:
        tier_label = format_canonical_decimal(tier_usdt) or str(tier_usdt)
        cache_key = (self._plugin_key(manifest), tier_label)
        cached = self._tier_rebalancers.get(cache_key)
        if cached is not None:
            return cached

        row = db.execute(
            f"""SELECT rebalancer_checkpoint_json, ledger_jsonl FROM {PORTFOLIO_SHADOW_STATE_TABLE}
                WHERE strategy_id=? AND strategy_version=? AND spec_sha256=? AND tier_key=?""",
            (manifest.strategy_id, manifest.strategy_version, manifest.spec_sha256, tier_label),
        ).fetchone()

        cfg = build_portfolio_safety_config(
            manifest,
            run_id=f"shv4-{manifest.strategy_id}-t{tier_label}-{manifest.spec_sha256[:8]}",
            sink=ExecutionSinkKind.SHADOW_SIM,
            initial_cash=tier_usdt,
        )
        if row is not None and row["rebalancer_checkpoint_json"]:
            ledger = (
                load_ledger_from_jsonl_text(row["ledger_jsonl"])
                if row["ledger_jsonl"]
                else None
            )
            engine = ExecutionSafetyEngine(cfg, ledger=ledger)
            if ledger is not None and (
                ledger.intent_events
                or ledger.order_events
                or ledger.fill_events
                or ledger.funding_events
                or ledger.reconciliation_events
                or ledger.risk_state_events
            ):
                engine._rebuild_state_from_ledger()
                sync_engine_event_counter(engine)
            rebalancer = PortfolioRebalancer(
                plugin,
                engine=engine,
                filter_resolver=self.filter_resolver,
                initial_cash=tier_usdt,
                impact_bps=self.impact_bps,
                sink=ExecutionSinkKind.SHADOW_SIM,
            )
            rebalancer.restore(json.loads(row["rebalancer_checkpoint_json"]))
            ckpt_ns = max(cycle_ms * NS_PER_MS, engine._last_processing_ns + 1_000)
            observed = rebalancer.build_observed_snapshot(checkpoint_ns=ckpt_ns)
            engine.bootstrap_and_reconcile(checkpoint_ns=ckpt_ns, observed_snapshot=observed)
            # Recover cumulative slippage across all persisted days.
            cum_slip = sum(
                (st.slippage_usdt for st in rebalancer.daily_stats.values()),
                ZERO,
            )
            self._cum_slippage[cache_key] = cum_slip
        else:
            rebalancer = PortfolioRebalancer(
                plugin,
                filter_resolver=self.filter_resolver,
                initial_cash=tier_usdt,
                impact_bps=self.impact_bps,
                sink=ExecutionSinkKind.SHADOW_SIM,
                start_ms=cycle_ms,
                run_id=cfg.run_id,
            )
            self._cum_slippage[cache_key] = ZERO

        self._tier_rebalancers[cache_key] = rebalancer
        return rebalancer

    @staticmethod
    def _tier_from_row(data: Mapping[str, Any]) -> PortfolioTierSnapshotRecord:
        require_contract(
            compute_tier_snapshot_payload_sha256(data) == data["payload_sha256"],
            "SHADOW_TIER_DIGEST_MISMATCH",
        )
        return PortfolioTierSnapshotRecord(
            strategy_id=data["strategy_id"],
            strategy_version=data["strategy_version"],
            spec_sha256=data["spec_sha256"],
            artifact_sha256=data["artifact_sha256"],
            tier_usdt=data["tier_usdt"],
            cycle_ms=int(data["cycle_ms"]),
            bar_cutoff_ms=int(data["bar_cutoff_ms"]),
            utc_day=int(data["utc_day"]),
            observation_id=data["observation_id"],
            initial_equity_usdt=data["initial_equity_usdt"],
            equity_before_usdt=data["equity_before_usdt"],
            equity_after_usdt=data["equity_after_usdt"],
            cash_usdt=data["cash_usdt"],
            fees_usdt=data["fees_usdt"],
            cumulative_fees_usdt=data["cumulative_fees_usdt"],
            slippage_usdt=data["slippage_usdt"],
            cumulative_slippage_usdt=data["cumulative_slippage_usdt"],
            funding_usdt=data["funding_usdt"],
            cumulative_funding_usdt=data["cumulative_funding_usdt"],
            turnover_usdt=data["turnover_usdt"],
            orders_executed_count=int(data["orders_executed_count"]),
            suppressed_count=int(data["suppressed_count"]),
            suppressed_by_symbol=MappingProxyType(json.loads(data["suppressed_by_symbol_json"])),
            suppressed_notional_usdt=data["suppressed_notional_usdt"],
            positions=MappingProxyType(json.loads(data["positions_json"])),
            target_weights=MappingProxyType(json.loads(data["target_weights_json"])),
            realized_weights=MappingProxyType(json.loads(data["realized_weights_json"])),
            gross_leverage=data["gross_leverage"],
            decision_sha256=data["decision_sha256"],
            state_sha256=data["state_sha256"],
            payload_sha256=data["payload_sha256"],
        )

    @classmethod
    def _cycle_from_row(
        cls,
        data: Mapping[str, Any],
        tier_rows: Sequence[Mapping[str, Any]],
    ) -> PortfolioShadowCycleRecord:
        require_contract(
            compute_portfolio_cycle_payload_sha256(data) == data["payload_sha256"],
            "SHADOW_PORTFOLIO_CYCLE_DIGEST_MISMATCH",
        )
        tiers = {r["tier_usdt"]: cls._tier_from_row(r) for r in tier_rows}
        return PortfolioShadowCycleRecord(
            observation_id=data["observation_id"],
            strategy_id=data["strategy_id"],
            strategy_version=data["strategy_version"],
            spec_sha256=data["spec_sha256"],
            artifact_sha256=data["artifact_sha256"],
            generation_id=data["generation_id"],
            cycle_ms=int(data["cycle_ms"]),
            bar_cutoff_ms=int(data["bar_cutoff_ms"]),
            utc_day=int(data["utc_day"]),
            observation_mode=data["observation_mode"],
            target_weights=MappingProxyType(json.loads(data["target_weights_json"])),
            catastrophe_stops=MappingProxyType(json.loads(data["catastrophe_stops_json"])),
            gross_leverage=data["gross_leverage"],
            decision_sha256=data["decision_sha256"],
            state_sha256=data["state_sha256"],
            source_publication_sha256=data["source_publication_sha256"],
            payload_sha256=data["payload_sha256"],
            tier_snapshots=MappingProxyType(tiers),
        )

    @contextmanager
    def _atomic_tier_write(self, manifest: CandidateManifestV2):
        """Transactionally guard SQLite write and evict mutated tier caches on rollback."""
        pkey = self._plugin_key(manifest)
        tier_keys = [
            (pkey, format_canonical_decimal(t) or str(t))
            for t in self.capital_tiers_usdt
        ]
        try:
            with self._write() as db:
                yield db
        except BaseException:
            for ck in tier_keys:
                self._tier_rebalancers.pop(ck, None)
                self._cum_slippage.pop(ck, None)
            raise

    def run_cycle(
        self,
        frame: CrossAssetFrameV2,
        *,
        marks: Mapping[str, Decimal | str | int] | None = None,
        atr_24h: Mapping[str, Decimal | str | int] | None = None,
        funding: Sequence[tuple[int, str, Decimal, Decimal]] = (),
    ) -> tuple[PortfolioShadowCycleRecord, ...]:
        """Evaluate every registered PortfolioPluginV2 once on frame and run all tiers in parallel."""
        require_contract(isinstance(frame, CrossAssetFrameV2), "INVALID_CROSS_ASSET_FRAME_V2")
        from .portfolio_rebalancer import _estimate_atr_24h_from_frame, _extract_marks_from_frame

        emitted: list[PortfolioShadowCycleRecord] = []
        utc_day = frame.cycle_ms // DAY_MS

        for manifest, plugin in self._plugins.values():
            with self._atomic_tier_write(manifest) as db:
                db.row_factory = sqlite3.Row
                existing = db.execute(
                    f"""SELECT * FROM {PORTFOLIO_SHADOW_CYCLES_TABLE}
                        WHERE strategy_id=? AND strategy_version=? AND spec_sha256=?
                          AND generation_id=? AND bar_cutoff_ms=? AND source_publication_sha256=?""",
                    (
                        manifest.strategy_id,
                        manifest.strategy_version,
                        manifest.spec_sha256,
                        frame.generation_id,
                        frame.bar_cutoff_ms,
                        frame.source_publication_sha256,
                    ),
                ).fetchone()
                if existing is not None:
                    t_rows = db.execute(
                        f"SELECT * FROM {PORTFOLIO_SHADOW_TIERS_TABLE} WHERE observation_id=?",
                        (existing["observation_id"],),
                    ).fetchall()
                    emitted.append(self._cycle_from_row(dict(existing), [dict(r) for r in t_rows]))
                    continue

                wm = db.execute(
                    f"""SELECT max(bar_cutoff_ms) AS max_cutoff, max(cycle_ms) AS max_cycle
                        FROM {PORTFOLIO_SHADOW_CYCLES_TABLE}
                        WHERE strategy_id=? AND strategy_version=? AND spec_sha256=?""",
                    (manifest.strategy_id, manifest.strategy_version, manifest.spec_sha256),
                ).fetchone()
                if wm is not None and wm["max_cutoff"] is not None:
                    require_contract(
                        frame.bar_cutoff_ms > int(wm["max_cutoff"])
                        and frame.cycle_ms >= int(wm["max_cycle"]),
                        "STALE_OR_OUT_OF_ORDER_FRAME",
                        f"{manifest.strategy_id} cutoff={frame.bar_cutoff_ms}<=watermark={wm['max_cutoff']}",
                    )

                prior_state = self._load_signal_state(db, manifest) or plugin.initial_state(
                    frame.cycle_ms
                )
                require_contract(
                    prior_state.symbol == PORTFOLIO_STATE_SYMBOL
                    and prior_state.spec_sha256 == manifest.spec_sha256,
                    "PORTFOLIO_STATE_IDENTITY_MISMATCH",
                )

                resolved_marks = _extract_marks_from_frame(frame, manifest.symbols, marks)
                resolved_atr = _estimate_atr_24h_from_frame(frame, manifest.symbols, atr_24h)
                filter_specs_map: dict[str, dict[str, Decimal]] = {}
                for sym in manifest.symbols:
                    eff = self.filter_resolver(sym, frame.bar_cutoff_ms)
                    if eff is not None:
                        filter_specs_map[sym] = {
                            "step_size": eff.lot_step,
                            "min_qty": eff.min_qty,
                            "min_notional": eff.min_notional,
                            "tick_size": eff.tick_size,
                            "min_notional_buffer": manifest.execution_profile.min_notional_buffer,
                        }

                # Evaluate plugin ONCE on identical frame for pure cross-tier signal parity.
                decision: PortfolioTargetDecisionV2 = plugin.evaluate_portfolio_v2(
                    frame,
                    state=prior_state,
                    positions=MappingProxyType({}),
                    equity_usdt=None,
                    filter_specs=filter_specs_map,
                )
                require_contract(
                    isinstance(decision, PortfolioTargetDecisionV2),
                    "INVALID_PORTFOLIO_DECISION",
                )
                next_state = decision.next_state or prior_state
                require_contract(
                    next_state.symbol == PORTFOLIO_STATE_SYMBOL
                    and next_state.strategy_id == manifest.strategy_id
                    and next_state.strategy_version == manifest.strategy_version
                    and next_state.spec_sha256 == manifest.spec_sha256
                    and next_state.state_version >= prior_state.state_version
                    and next_state.updated_ms >= prior_state.updated_ms
                    and next_state.updated_ms <= frame.cycle_ms,
                    "INVALID_NEXT_PORTFOLIO_STATE",
                )

                observation_id = canonical_sha256(
                    [
                        manifest.strategy_id,
                        manifest.strategy_version,
                        manifest.spec_sha256,
                        frame.generation_id,
                        frame.bar_cutoff_ms,
                        frame.cycle_ms,
                        frame.source_publication_sha256,
                    ]
                )
                weights_dict = {
                    s: format_canonical_decimal(w) or "0"
                    for s, w in sorted(decision.target_weights.items())
                }
                stops_dict = {
                    s: format_canonical_decimal(p) or "0"
                    for s, p in sorted(decision.catastrophe_stops.items())
                }
                target_weights_json = canonical_encode(weights_dict)
                catastrophe_stops_json = canonical_encode(stops_dict)
                gross_lev_str = format_canonical_decimal(decision.gross_leverage) or "0"

                cycle_fields: dict[str, Any] = {
                    "observation_id": observation_id,
                    "strategy_id": manifest.strategy_id,
                    "strategy_version": manifest.strategy_version,
                    "spec_sha256": manifest.spec_sha256,
                    "artifact_sha256": manifest.artifact_sha256,
                    "generation_id": frame.generation_id,
                    "cycle_ms": frame.cycle_ms,
                    "bar_cutoff_ms": frame.bar_cutoff_ms,
                    "utc_day": utc_day,
                    "observation_mode": SHADOW_OBSERVATION_MODE,
                    "target_weights_json": target_weights_json,
                    "catastrophe_stops_json": catastrophe_stops_json,
                    "gross_leverage": gross_lev_str,
                    "decision_sha256": decision.decision_sha256,
                    "state_sha256": next_state.state_sha256,
                    "source_publication_sha256": frame.source_publication_sha256,
                }
                cycle_payload_sha = compute_portfolio_cycle_payload_sha256(cycle_fields)

                # Persist shared signal StrategyStateV2 (symbol="PORTFOLIO").
                db.execute(
                    f"""INSERT INTO {PORTFOLIO_SHADOW_STATE_TABLE}
                        (strategy_id,strategy_version,spec_sha256,tier_key,state_version,
                         updated_ms,state_json,state_sha256,rebalancer_checkpoint_json,ledger_jsonl)
                        VALUES (?,?,?,'SIGNAL',?,?,?,?,NULL,NULL)
                        ON CONFLICT(strategy_id,strategy_version,spec_sha256,tier_key) DO UPDATE SET
                            state_version=excluded.state_version,
                            updated_ms=excluded.updated_ms,
                            state_json=excluded.state_json,
                            state_sha256=excluded.state_sha256""",
                    (
                        manifest.strategy_id,
                        manifest.strategy_version,
                        manifest.spec_sha256,
                        next_state.state_version,
                        next_state.updated_ms,
                        next_state.to_json(),
                        next_state.state_sha256,
                    ),
                )
                db.execute(
                    f"""INSERT INTO {PORTFOLIO_SHADOW_CYCLES_TABLE} (
                        observation_id,strategy_id,strategy_version,spec_sha256,artifact_sha256,
                        generation_id,cycle_ms,bar_cutoff_ms,utc_day,observation_mode,
                        target_weights_json,catastrophe_stops_json,gross_leverage,
                        decision_sha256,state_sha256,source_publication_sha256,payload_sha256
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        cycle_fields["observation_id"],
                        cycle_fields["strategy_id"],
                        cycle_fields["strategy_version"],
                        cycle_fields["spec_sha256"],
                        cycle_fields["artifact_sha256"],
                        cycle_fields["generation_id"],
                        cycle_fields["cycle_ms"],
                        cycle_fields["bar_cutoff_ms"],
                        cycle_fields["utc_day"],
                        cycle_fields["observation_mode"],
                        cycle_fields["target_weights_json"],
                        cycle_fields["catastrophe_stops_json"],
                        cycle_fields["gross_leverage"],
                        cycle_fields["decision_sha256"],
                        cycle_fields["state_sha256"],
                        cycle_fields["source_publication_sha256"],
                        cycle_payload_sha,
                    ),
                )

                tier_records: dict[str, PortfolioTierSnapshotRecord] = {}
                for tier_usdt in self.capital_tiers_usdt:
                    tier_label = format_canonical_decimal(tier_usdt) or str(tier_usdt)
                    rebalancer = self._get_or_restore_tier_rebalancer(
                        db,
                        manifest=manifest,
                        plugin=plugin,
                        tier_usdt=tier_usdt,
                        cycle_ms=frame.cycle_ms,
                    )
                    rebalancer.state = next_state
                    res = rebalancer.rebalance_decision(
                        decision,
                        marks=resolved_marks,
                        atr_24h=resolved_atr,
                        funding=funding,
                        now_ms=frame.cycle_ms,
                    )
                    cache_key = (self._plugin_key(manifest), tier_label)
                    cum_slip = self._cum_slippage.get(cache_key, ZERO) + res.slippage_usdt
                    self._cum_slippage[cache_key] = cum_slip

                    sup_by_sym: dict[str, int] = {}
                    sup_notional = ZERO
                    for idx_s, sev in enumerate(res.suppressed):
                        sup_by_sym[sev.symbol] = sup_by_sym.get(sev.symbol, 0) + 1
                        sup_notional += sev.raw_notional_usdt
                        ev_id = canonical_sha256(
                            [observation_id, tier_label, sev.symbol, sev.reason, idx_s]
                        )
                        db.execute(
                            f"""INSERT OR IGNORE INTO {PORTFOLIO_SHADOW_SUPPRESSED_TABLE} (
                                event_id,strategy_id,strategy_version,spec_sha256,tier_usdt,
                                cycle_ms,utc_day,symbol,target_weight,raw_qty,floored_qty,
                                raw_notional_usdt,floored_notional_usdt,min_notional_floor_usdt,
                                min_notional_buffer,reason,action
                            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (
                                ev_id,
                                manifest.strategy_id,
                                manifest.strategy_version,
                                manifest.spec_sha256,
                                tier_label,
                                frame.cycle_ms,
                                utc_day,
                                sev.symbol,
                                format_canonical_decimal(sev.target_weight) or "0",
                                format_canonical_decimal(sev.raw_qty) or "0",
                                format_canonical_decimal(sev.floored_qty) or "0",
                                format_canonical_decimal(sev.raw_notional_usdt) or "0",
                                format_canonical_decimal(sev.floored_notional_usdt) or "0",
                                format_canonical_decimal(sev.min_notional_floor_usdt) or "0",
                                format_canonical_decimal(sev.min_notional_buffer) or "1",
                                sev.reason,
                                sev.action,
                            ),
                        )

                    pos_dict = {
                        s: format_canonical_decimal(q) or "0"
                        for s, q in sorted(res.positions_after.items())
                    }
                    real_w_dict = {
                        s: format_canonical_decimal(w) or "0"
                        for s, w in sorted(res.realized_weights_after.items())
                    }
                    tier_fields: dict[str, Any] = {
                        "strategy_id": manifest.strategy_id,
                        "strategy_version": manifest.strategy_version,
                        "spec_sha256": manifest.spec_sha256,
                        "artifact_sha256": manifest.artifact_sha256,
                        "tier_usdt": tier_label,
                        "cycle_ms": frame.cycle_ms,
                        "bar_cutoff_ms": frame.bar_cutoff_ms,
                        "utc_day": utc_day,
                        "observation_id": observation_id,
                        "initial_equity_usdt": tier_label,
                        "equity_before_usdt": format_canonical_decimal(res.equity_before_usdt) or "0",
                        "equity_after_usdt": format_canonical_decimal(res.equity_after_usdt) or "0",
                        "cash_usdt": format_canonical_decimal(rebalancer.engine.cash) or "0",
                        "fees_usdt": format_canonical_decimal(res.fees_usdt) or "0",
                        "cumulative_fees_usdt": (
                            format_canonical_decimal(rebalancer.engine.total_fees_usdt) or "0"
                        ),
                        "slippage_usdt": format_canonical_decimal(res.slippage_usdt) or "0",
                        "cumulative_slippage_usdt": format_canonical_decimal(cum_slip) or "0",
                        "funding_usdt": format_canonical_decimal(res.funding_usdt) or "0",
                        "cumulative_funding_usdt": (
                            format_canonical_decimal(rebalancer.engine.total_funding_usdt) or "0"
                        ),
                        "turnover_usdt": format_canonical_decimal(res.turnover_usdt) or "0",
                        "orders_executed_count": len(res.executed_orders),
                        "suppressed_count": len(res.suppressed),
                        "suppressed_by_symbol_json": canonical_encode(dict(sorted(sup_by_sym.items()))),
                        "suppressed_notional_usdt": format_canonical_decimal(sup_notional) or "0",
                        "positions_json": canonical_encode(pos_dict),
                        "target_weights_json": target_weights_json,
                        "realized_weights_json": canonical_encode(real_w_dict),
                        "gross_leverage": format_canonical_decimal(res.gross_leverage_after) or "0",
                        "decision_sha256": decision.decision_sha256,
                        "state_sha256": next_state.state_sha256,
                    }
                    tier_payload_sha = compute_tier_snapshot_payload_sha256(tier_fields)
                    db.execute(
                        f"""INSERT INTO {PORTFOLIO_SHADOW_TIERS_TABLE} (
                            strategy_id,strategy_version,spec_sha256,artifact_sha256,tier_usdt,
                            cycle_ms,bar_cutoff_ms,utc_day,observation_id,
                            initial_equity_usdt,equity_before_usdt,equity_after_usdt,cash_usdt,
                            fees_usdt,cumulative_fees_usdt,slippage_usdt,cumulative_slippage_usdt,
                            funding_usdt,cumulative_funding_usdt,turnover_usdt,
                            orders_executed_count,suppressed_count,suppressed_by_symbol_json,
                            suppressed_notional_usdt,positions_json,target_weights_json,
                            realized_weights_json,gross_leverage,decision_sha256,state_sha256,
                            payload_sha256
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            tier_fields["strategy_id"],
                            tier_fields["strategy_version"],
                            tier_fields["spec_sha256"],
                            tier_fields["artifact_sha256"],
                            tier_fields["tier_usdt"],
                            tier_fields["cycle_ms"],
                            tier_fields["bar_cutoff_ms"],
                            tier_fields["utc_day"],
                            tier_fields["observation_id"],
                            tier_fields["initial_equity_usdt"],
                            tier_fields["equity_before_usdt"],
                            tier_fields["equity_after_usdt"],
                            tier_fields["cash_usdt"],
                            tier_fields["fees_usdt"],
                            tier_fields["cumulative_fees_usdt"],
                            tier_fields["slippage_usdt"],
                            tier_fields["cumulative_slippage_usdt"],
                            tier_fields["funding_usdt"],
                            tier_fields["cumulative_funding_usdt"],
                            tier_fields["turnover_usdt"],
                            tier_fields["orders_executed_count"],
                            tier_fields["suppressed_count"],
                            tier_fields["suppressed_by_symbol_json"],
                            tier_fields["suppressed_notional_usdt"],
                            tier_fields["positions_json"],
                            tier_fields["target_weights_json"],
                            tier_fields["realized_weights_json"],
                            tier_fields["gross_leverage"],
                            tier_fields["decision_sha256"],
                            tier_fields["state_sha256"],
                            tier_payload_sha,
                        ),
                    )
                    db.execute(
                        f"""INSERT INTO {PORTFOLIO_SHADOW_STATE_TABLE}
                            (strategy_id,strategy_version,spec_sha256,tier_key,state_version,
                             updated_ms,state_json,state_sha256,rebalancer_checkpoint_json,ledger_jsonl)
                            VALUES (?,?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(strategy_id,strategy_version,spec_sha256,tier_key) DO UPDATE SET
                                state_version=excluded.state_version,
                                updated_ms=excluded.updated_ms,
                                state_json=excluded.state_json,
                                state_sha256=excluded.state_sha256,
                                rebalancer_checkpoint_json=excluded.rebalancer_checkpoint_json,
                                ledger_jsonl=excluded.ledger_jsonl""",
                        (
                            manifest.strategy_id,
                            manifest.strategy_version,
                            manifest.spec_sha256,
                            tier_label,
                            next_state.state_version,
                            next_state.updated_ms,
                            next_state.to_json(),
                            next_state.state_sha256,
                            canonical_encode(rebalancer.checkpoint()),
                            serialize_ledger_to_jsonl(rebalancer.engine.ledger),
                        ),
                    )
                    tier_records[tier_label] = self._tier_from_row(
                        {**tier_fields, "payload_sha256": tier_payload_sha}
                    )

                emitted.append(
                    PortfolioShadowCycleRecord(
                        observation_id=observation_id,
                        strategy_id=manifest.strategy_id,
                        strategy_version=manifest.strategy_version,
                        spec_sha256=manifest.spec_sha256,
                        artifact_sha256=manifest.artifact_sha256,
                        generation_id=frame.generation_id,
                        cycle_ms=frame.cycle_ms,
                        bar_cutoff_ms=frame.bar_cutoff_ms,
                        utc_day=utc_day,
                        observation_mode=SHADOW_OBSERVATION_MODE,
                        target_weights=MappingProxyType(weights_dict),
                        catastrophe_stops=MappingProxyType(stops_dict),
                        gross_leverage=gross_lev_str,
                        decision_sha256=decision.decision_sha256,
                        state_sha256=next_state.state_sha256,
                        source_publication_sha256=frame.source_publication_sha256,
                        payload_sha256=cycle_payload_sha,
                        tier_snapshots=MappingProxyType(tier_records),
                    )
                )
        return tuple(emitted)

    def list_portfolio_cycles(
        self,
        *,
        strategy_id: str | None = None,
        limit: int = 100,
    ) -> tuple[PortfolioShadowCycleRecord, ...]:
        require_exact_int(limit, "limit", minimum=1, maximum=1000)
        with self._read() as db:
            rows = db.execute(
                f"""SELECT * FROM {PORTFOLIO_SHADOW_CYCLES_TABLE}
                    WHERE (? IS NULL OR strategy_id=?)
                    ORDER BY cycle_ms DESC LIMIT ?""",
                (strategy_id, strategy_id, limit),
            ).fetchall()
            out: list[PortfolioShadowCycleRecord] = []
            for row in rows:
                t_rows = db.execute(
                    f"SELECT * FROM {PORTFOLIO_SHADOW_TIERS_TABLE} WHERE observation_id=?",
                    (row["observation_id"],),
                ).fetchall()
                out.append(self._cycle_from_row(dict(row), [dict(r) for r in t_rows]))
        return tuple(out)

    def list_tier_snapshots(
        self,
        *,
        strategy_id: str | None = None,
        tier_usdt: Decimal | str | None = None,
        limit: int = 500,
    ) -> tuple[PortfolioTierSnapshotRecord, ...]:
        require_exact_int(limit, "limit", minimum=1, maximum=5000)
        tier_str = (
            format_canonical_decimal(parse_strict_decimal(tier_usdt, "tier_usdt", positive=True))
            if tier_usdt is not None
            else None
        )
        with self._read() as db:
            rows = db.execute(
                f"""SELECT * FROM {PORTFOLIO_SHADOW_TIERS_TABLE}
                    WHERE (? IS NULL OR strategy_id=?) AND (? IS NULL OR tier_usdt=?)
                    ORDER BY cycle_ms DESC, tier_usdt ASC LIMIT ?""",
                (strategy_id, strategy_id, tier_str, tier_str, limit),
            ).fetchall()
        return tuple(self._tier_from_row(dict(r)) for r in rows)

    def list_suppressed_events(
        self,
        *,
        strategy_id: str | None = None,
        tier_usdt: Decimal | str | None = None,
        symbol: str | None = None,
        limit: int = 500,
    ) -> tuple[dict[str, Any], ...]:
        require_exact_int(limit, "limit", minimum=1, maximum=5000)
        tier_str = (
            format_canonical_decimal(parse_strict_decimal(tier_usdt, "tier_usdt", positive=True))
            if tier_usdt is not None
            else None
        )
        with self._read() as db:
            rows = db.execute(
                f"""SELECT * FROM {PORTFOLIO_SHADOW_SUPPRESSED_TABLE}
                    WHERE (? IS NULL OR strategy_id=?)
                      AND (? IS NULL OR tier_usdt=?)
                      AND (? IS NULL OR symbol=?)
                    ORDER BY cycle_ms DESC LIMIT ?""",
                (strategy_id, strategy_id, tier_str, tier_str, symbol, symbol, limit),
            ).fetchall()
        return tuple(dict(r) for r in rows)

