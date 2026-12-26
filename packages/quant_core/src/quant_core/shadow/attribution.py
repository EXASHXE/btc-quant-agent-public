"""Pure-stdlib shadow observation/tier/cycle digest verification, V4 DDL, and attribution records."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from ..manifest_loader import DEFAULT_SHADOW_CAPITAL_TIERS
from ..strategy_contracts import canonical_sha256, require_contract

PORTFOLIO_SHADOW_CYCLES_TABLE = "shadow_v4_portfolio_cycles"
PORTFOLIO_SHADOW_TIERS_TABLE = "shadow_v4_tier_snapshots"
PORTFOLIO_SHADOW_STATE_TABLE = "shadow_v4_state"
PORTFOLIO_SHADOW_SUPPRESSED_TABLE = "shadow_v4_suppressed_events"
DEFAULT_SHADOW_CAPITAL_TIERS_USDT = DEFAULT_SHADOW_CAPITAL_TIERS

PORTFOLIO_SHADOW_CYCLES_DELETE_TRIGGER_SQL = f"""CREATE TRIGGER IF NOT EXISTS retain_shadow_v4_cycles
        BEFORE DELETE ON {PORTFOLIO_SHADOW_CYCLES_TABLE}
        BEGIN SELECT RAISE(ABORT,'IMMUTABLE_SHADOW_OBSERVATION'); END"""
PORTFOLIO_SHADOW_TIERS_DELETE_TRIGGER_SQL = f"""CREATE TRIGGER IF NOT EXISTS retain_shadow_v4_tiers
        BEFORE DELETE ON {PORTFOLIO_SHADOW_TIERS_TABLE}
        BEGIN SELECT RAISE(ABORT,'IMMUTABLE_SHADOW_OBSERVATION'); END"""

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
    PORTFOLIO_SHADOW_CYCLES_DELETE_TRIGGER_SQL,
    f"""CREATE TRIGGER IF NOT EXISTS immutable_shadow_v4_tiers
        BEFORE UPDATE ON {PORTFOLIO_SHADOW_TIERS_TABLE}
        BEGIN SELECT RAISE(ABORT,'IMMUTABLE_SHADOW_OBSERVATION'); END""",
    PORTFOLIO_SHADOW_TIERS_DELETE_TRIGGER_SQL,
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


def tier_snapshot_from_row(data: Mapping[str, Any]) -> PortfolioTierSnapshotRecord:
    """Verify SHA-256 digest and materialize an immutable PortfolioTierSnapshotRecord."""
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


def portfolio_cycle_from_row(
    data: Mapping[str, Any],
    tier_rows: Sequence[Mapping[str, Any]],
) -> PortfolioShadowCycleRecord:
    """Verify SHA-256 digest and materialize a PortfolioShadowCycleRecord with tier snapshots."""
    require_contract(
        compute_portfolio_cycle_payload_sha256(data) == data["payload_sha256"],
        "SHADOW_PORTFOLIO_CYCLE_DIGEST_MISMATCH",
    )
    tiers = {r["tier_usdt"]: tier_snapshot_from_row(r) for r in tier_rows}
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
