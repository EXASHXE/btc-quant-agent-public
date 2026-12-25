"""Isolated L4 Forward Shadow execution lane façade for StrategyPluginV2 and ABI-V4 portfolios.

Persists V2 shadow observations, V4 multi-tier portfolio shadow cycles, and
restart-safe StrategyStateV2 into prospective_scorecard.sqlite (app_id
0x51573253, DELETE journal mode) with hard code-level isolation blocking
SHADOW_ONLY / SHADOW_OBSERVATION strategies from Layer 3 execution.

Decomposed into ``quant_core.shadow.{legacy_v2,portfolio_lane,attribution}``;
this module preserves complete backward-compatible re-exports for all public
and internal symbols.
"""

from __future__ import annotations

from .shadow import (
    DEFAULT_SHADOW_CAPITAL_TIERS_USDT,
    PORTFOLIO_SHADOW_CYCLES_TABLE,
    PORTFOLIO_SHADOW_STATE_TABLE,
    PORTFOLIO_SHADOW_SUPPRESSED_TABLE,
    PORTFOLIO_SHADOW_TIERS_TABLE,
    PORTFOLIO_SHADOW_V4_DDL,
    SHADOW_CYCLES_TABLE,
    SHADOW_OBSERVATION_MODE,
    SHADOW_OBSERVATIONS_TABLE,
    SHADOW_STATE_TABLE,
    SHADOW_V2_DDL,
    PortfolioShadowCycleRecord,
    PortfolioShadowLaneV2,
    PortfolioTierSnapshotRecord,
    ShadowIsolationError,
    ShadowLaneV2,
    ShadowObservationRecord,
    assert_layer3_eligible,
    compute_portfolio_cycle_payload_sha256,
    compute_shadow_payload_sha256,
    compute_tier_snapshot_payload_sha256,
)

__all__ = [
    "DEFAULT_SHADOW_CAPITAL_TIERS_USDT",
    "PORTFOLIO_SHADOW_CYCLES_TABLE",
    "PORTFOLIO_SHADOW_STATE_TABLE",
    "PORTFOLIO_SHADOW_SUPPRESSED_TABLE",
    "PORTFOLIO_SHADOW_TIERS_TABLE",
    "PORTFOLIO_SHADOW_V4_DDL",
    "SHADOW_CYCLES_TABLE",
    "SHADOW_OBSERVATIONS_TABLE",
    "SHADOW_OBSERVATION_MODE",
    "SHADOW_STATE_TABLE",
    "SHADOW_V2_DDL",
    "PortfolioShadowCycleRecord",
    "PortfolioShadowLaneV2",
    "PortfolioTierSnapshotRecord",
    "ShadowIsolationError",
    "ShadowLaneV2",
    "ShadowObservationRecord",
    "assert_layer3_eligible",
    "compute_portfolio_cycle_payload_sha256",
    "compute_shadow_payload_sha256",
    "compute_tier_snapshot_payload_sha256",
]
