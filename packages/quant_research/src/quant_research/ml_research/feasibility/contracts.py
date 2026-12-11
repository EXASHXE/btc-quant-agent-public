"""Canonical pre-count contracts, causal clocks, fold specs, and seal verification for ML-02A."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from ..._common import DAY, HOUR, MINUTE, ResearchError, digest, jsonable, local_path
from ...ml_data.feature_store.runtime import stream_file_sha256
from ...ml_data.readers import research_holdout_start_ms

# ---------------------------------------------------------------------------
# Immutable Time, Grid, and Boundary Constants (M01 / M03)
# ---------------------------------------------------------------------------

HOLDOUT_CUTOFF_MS: int = 1777593600000  # 2026-05-01T00:00:00Z
WARMUP_START_MS: int = 1638316800000  # 2021-12-01T00:00:00Z
CV_START_MS: int = 1640995200000  # 2022-01-01T00:00:00Z
V15_WF_EXPOSED_START_MS: int = 1730419200000  # 2024-11-01T00:00:00Z

ANCHOR_FRAME_MS: int = HOUR  # 3_600_000 (1h)
EXEC_FRAME_MS: int = 5 * MINUTE  # 300_000 (5m)
MAX_HOLD_MS: int = DAY  # 86_400_000 (24h, EXIT_A_FIXED_TB_24H)
BLOCK_WIDTH_MS: int = 48 * HOUR  # 172_800_000 (48h calendar blocks)
PURGE_ENTRY_MS: int = 48 * HOUR  # 172_800_000 (train entry <= val_start - 48h)
PURGE_HORIZON_GAP_MS: int = 24 * HOUR  # 86_400_000 (train horizon_end <= val_start - 24h)
EMBARGO_MS: int = 48 * HOUR  # 172_800_000 (non-expanding post-val embargo)

HIGHER_FRAME_STALENESS_MS: Mapping[str, int] = {
    "4h": 8 * HOUR,
    "1d": 48 * HOUR,
}

# Verified DATA04 R2 v2 read-only feature store pins
EXPECTED_STORE_MANIFEST_SHA256: str = (
    "bc2a3cc48ed30a8350dce35889cf995f87978bc1ad509b5bc3d90577692dad44"
)
EXPECTED_STORE_CONTENT_HASH: str = (
    "17ee3d63b8760d5759b850668aa723f43f14e52abc7903b3b0dc64d1d7fd7a03"
)
EXPECTED_REGISTRY_HASH: str = (
    "645dca17ac1c1cd2618a1a4ab07770a1e92a6d225fec569fc061abeed1a0d80c"
)
EXPECTED_SOURCE_MANIFEST_SHA256: str = (
    "904f968d90e9ab4fa2a836cc2d504c5e55bda5e4c1032d155dd52ffd6afcb4fe"
)

PRIMARY_SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")

# Forbidden raw-price / outcome column names: outcome-blind scanner must never consume these.
FORBIDDEN_OUTCOME_OR_RAW_PRICE_COLUMNS: frozenset[str] = frozenset(
    {
        "open",
        "high",
        "low",
        "close",
        "spot_close",
        "mark_close",
        "index_close",
        "premium_close",
        "forward_return",
        "fwd_ret",
        "y_net_r",
        "y_net_R",
        "y_bin",
        "net_pnl",
        "realized_r",
        "exit_price",
        "exit_ms",
        "barrier_hit",
    }
)

AUX_CLOCK_PREFIXES: tuple[str, ...] = (
    "spot",
    "mark",
    "index",
    "premium",
    "funding",
    "oi",
    "xasset_btc",
)


def ms_to_iso_utc(ms: int) -> str:
    """Format epoch milliseconds as strict ISO-8601 UTC string."""
    return datetime.fromtimestamp(ms / 1000.0, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def next_eligible_5m_open_ms(actionable_ms: int, *, exec_frame_ms: int = EXEC_FRAME_MS) -> int:
    """Return the earliest 5m bar open timestamp >= actionable_ms (M01).

    Prevents impossible retroactive fills at bar close when data availability is delayed
    (available_ms > close_ms). Exact multiples of 5m map to themselves; any positive delay
    advances to the next 5m boundary.
    """
    if type(actionable_ms) is not int or actionable_ms < 0:
        raise ResearchError(f"actionable_ms must be a non-negative int, got {actionable_ms!r}")
    if exec_frame_ms <= 0:
        raise ResearchError(f"exec_frame_ms must be positive, got {exec_frame_ms!r}")
    return ((actionable_ms + exec_frame_ms - 1) // exec_frame_ms) * exec_frame_ms


def global_block_id(
    entry_ms: int,
    *,
    epoch_origin_ms: int = CV_START_MS,
    block_width_ms: int = BLOCK_WIDTH_MS,
) -> int:
    """Map an entry timestamp to its unique global 48h calendar block index (M03)."""
    return (entry_ms - epoch_origin_ms) // block_width_ms


def theoretical_max_48h_blocks(
    start_ms: int,
    end_ms: int,
    *,
    block_width_ms: int = BLOCK_WIDTH_MS,
) -> int:
    """Return exact ceiling count of disjoint 48h blocks overlapping half-open [start_ms, end_ms)."""
    if end_ms <= start_ms:
        return 0
    return math.ceil((end_ms - start_ms) / float(block_width_ms))


# ---------------------------------------------------------------------------
# Canonical Folds, Candidate Rule, Ablation Features & Model Contracts
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FoldSpec:
    """Half-open chronological expanding CV fold specification (M03)."""

    fold: str
    train_start_ms: int
    train_end_ms: int
    val_start_ms: int
    val_end_ms: int
    overlaps_v15_wf: bool | Literal["PARTIAL_FROM_2024_11_01"]

    def __post_init__(self) -> None:
        if not (self.train_start_ms < self.train_end_ms <= self.val_start_ms < self.val_end_ms):
            raise ResearchError(f"Invalid fold boundaries for {self.fold!r}")
        if self.val_end_ms > HOLDOUT_CUTOFF_MS:
            raise ResearchError(
                f"Fold {self.fold!r} val_end_ms ({self.val_end_ms}) exceeds holdout cutoff ({HOLDOUT_CUTOFF_MS})"
            )

    @property
    def train_eligible_end_entry_ms(self) -> int:
        """Latest eligible training entry_ms under 48h pre-val purge."""
        return self.val_start_ms - PURGE_ENTRY_MS

    @property
    def train_eligible_end_horizon_ms(self) -> int:
        """Latest eligible training label_horizon_end_ms under 24h post-horizon purge gap."""
        return self.val_start_ms - PURGE_HORIZON_GAP_MS

    @property
    def val_eligible_end_entry_ms(self) -> int:
        """Latest eligible validation entry_ms so entry + 24h <= val_end_ms."""
        return self.val_end_ms - MAX_HOLD_MS

    @property
    def train_theoretical_max_48h_blocks(self) -> int:
        return theoretical_max_48h_blocks(self.train_start_ms, self.train_eligible_end_entry_ms)

    @property
    def val_theoretical_max_48h_blocks(self) -> int:
        return theoretical_max_48h_blocks(self.val_start_ms, self.val_eligible_end_entry_ms)

    def as_dict(self) -> dict[str, Any]:
        return {
            "fold": self.fold,
            "train_utc": [ms_to_iso_utc(self.train_start_ms), ms_to_iso_utc(self.train_end_ms)],
            "train_ms": [self.train_start_ms, self.train_end_ms],
            "val_utc": [ms_to_iso_utc(self.val_start_ms), ms_to_iso_utc(self.val_end_ms)],
            "val_ms": [self.val_start_ms, self.val_end_ms],
            "train_theoretical_max_48h_blocks": self.train_theoretical_max_48h_blocks,
            "val_theoretical_max_48h_blocks": self.val_theoretical_max_48h_blocks,
            "overlaps_v15_wf": self.overlaps_v15_wf,
        }


CANONICAL_FOLDS: tuple[FoldSpec, ...] = (
    FoldSpec(
        fold="F1",
        train_start_ms=1640995200000,  # 2022-01-01T00:00:00Z
        train_end_ms=1704067200000,  # 2024-01-01T00:00:00Z
        val_start_ms=1704067200000,  # 2024-01-01T00:00:00Z
        val_end_ms=1719792000000,  # 2024-07-01T00:00:00Z
        overlaps_v15_wf=False,
    ),
    FoldSpec(
        fold="F2",
        train_start_ms=1640995200000,
        train_end_ms=1719792000000,  # 2024-07-01T00:00:00Z
        val_start_ms=1719792000000,
        val_end_ms=1735689600000,  # 2025-01-01T00:00:00Z
        overlaps_v15_wf="PARTIAL_FROM_2024_11_01",
    ),
    FoldSpec(
        fold="F3",
        train_start_ms=1640995200000,
        train_end_ms=1735689600000,  # 2025-01-01T00:00:00Z
        val_start_ms=1735689600000,
        val_end_ms=1751328000000,  # 2025-07-01T00:00:00Z
        overlaps_v15_wf=True,
    ),
    FoldSpec(
        fold="F4",
        train_start_ms=1640995200000,
        train_end_ms=1751328000000,  # 2025-07-01T00:00:00Z
        val_start_ms=1751328000000,
        val_end_ms=1767225600000,  # 2026-01-01T00:00:00Z
        overlaps_v15_wf=True,
    ),
    FoldSpec(
        fold="F5",
        train_start_ms=1640995200000,
        train_end_ms=1767225600000,  # 2026-01-01T00:00:00Z
        val_start_ms=1767225600000,
        val_end_ms=1777593600000,  # 2026-05-01T00:00:00Z
        overlaps_v15_wf=True,
    ),
)


@dataclass(frozen=True, slots=True)
class CandidateRuleSpec:
    """Frozen outcome-free, occupancy-free candidate generator rule (M01)."""

    pool_id: str = "VOL_COMPRESSION_RELEASE_POOL_V1"
    signal_frame: str = "1h"
    bar_width_ms: int = ANCHOR_FRAME_MS
    warmup_bars_min: int = 300
    contiguous_prior_bars_min: int = 20
    bb_width_pct_rank_60_max: float = 0.35
    vol_compression_ratio_6_60_max: float = 0.85
    donchian_long_min: float = 0.90
    donchian_short_max: float = 0.10
    atr_pct_14_min: float = 0.0040
    cooldown_ms: int = 6 * HOUR
    max_hold_ms: int = MAX_HOLD_MS
    exec_frame_ms: int = EXEC_FRAME_MS

    def as_dict(self) -> dict[str, Any]:
        return {
            "pool_id": self.pool_id,
            "signal_frame": self.signal_frame,
            "bar_width_ms": self.bar_width_ms,
            "warmup_bars_min": self.warmup_bars_min,
            "contiguous_prior_bars_min": self.contiguous_prior_bars_min,
            "bb_width_pct_rank_60_max": str(self.bb_width_pct_rank_60_max),
            "vol_compression_ratio_6_60_max": str(self.vol_compression_ratio_6_60_max),
            "donchian_long_min": str(self.donchian_long_min),
            "donchian_short_max": str(self.donchian_short_max),
            "atr_pct_14_min": str(self.atr_pct_14_min),
            "cooldown_ms": self.cooldown_ms,
            "max_hold_ms": self.max_hold_ms,
            "exec_frame_ms": self.exec_frame_ms,
        }

    @property
    def rule_hash(self) -> str:
        return digest(jsonable(self.as_dict()))


@dataclass(frozen=True, slots=True)
class FeatureAblationSpec:
    """Canonical A1..A4 causal feature set bound to DATA04 QUANT_ML_FEATURE_STORE_V1."""

    a1_price_only: tuple[str, ...] = (
        "log_return_1",
        "log_return_4",
        "log_return_12",
        "log_return_24",
        "reversal_1_vs_12",
        "ema_slope_20_atr",
        "ema_bias_20_pct",
        "ema_stretch_atr_20",
        "donchian_pos_20",
        "swing_high_dist_20_atr",
        "swing_low_dist_20_atr",
        "rsi_14",
        "atr_pct_14",
        "realized_vol_6",
        "realized_vol_20",
        "realized_vol_60",
        "realized_vol_20_daily_equiv",
        "realized_vol_24h_equiv",
        "bb_width_20",
        "vol_compression_ratio_6_60",
        "bb_width_pct_rank_60",
    )
    a2_volume_liquidity: tuple[str, ...] = (
        "rel_quote_volume_20",
        "rel_trade_count_20",
        "avg_ticket_usdt_rel_20",
        "taker_buy_imbalance",
        "cvd_quote_norm_20",
        "amihud_illiquidity_20",
    )
    a3a_core_derivatives: tuple[str, ...] = (
        "funding_event_carry_bps_day",
        "funding_event_carry_skew_6_30_bps_day",
        "funding_event_interval_hours",
        "funding_event_window_ready",
        "oi_log_change_1",
        "oi_log_change_6",
        "oi_to_quote_vol_20",
        "price_oi_interaction_6",
        "funding_oi_crowding_6",
        "perp_spot_basis_bps",
        "perp_spot_basis_change_6_bps",
        "mark_index_basis_bps",
        "premium_index_bps",
    )
    a3b_oi_ratios_conditional: tuple[str, ...] = (
        "top_trader_ls_log_ratio",
        "top_trader_acct_ls_log_ratio",
        "global_ls_log_ratio",
        "taker_ls_vol_log_ratio",
    )
    a4_regime_1h: tuple[str, ...] = (
        "vol_regime_pct_rank_30",
        "trend_efficiency_20",
        "regime_state_code",
        "vol_overlay_code",
        "liquidity_overlay_pct_rank_30",
        "crowding_overlay_score",
        "asset_scale_log_qvol_30",
        "asset_vol_baseline_60",
    )
    a4_regime_4h_asof_raw: tuple[str, ...] = (
        "regime_state_code",
        "ema_slope_20_atr",
        "trend_efficiency_20",
        "vol_overlay_code",
    )
    a4_regime_1d_asof_raw: tuple[str, ...] = (
        "regime_state_code",
        "ema_slope_20_atr",
        "trend_efficiency_20",
        "vol_overlay_code",
    )
    a4_cross_asset_non_btc: tuple[str, ...] = (
        "rel_return_vs_btc_6",
        "rel_return_vs_btc_24",
        "rolling_corr_btc_24",
        "rolling_beta_btc_24",
        "btc_residual_return_24",
        "btc_context_ret_6",
        "btc_context_vol_24",
    )
    excluded_legacy_features: tuple[str, ...] = ("funding_skew_bar_6_30_bps",)

    @property
    def a4_regime_4h_prefixed(self) -> tuple[str, ...]:
        return tuple(f"ctx_4h_{c}" for c in self.a4_regime_4h_asof_raw)

    @property
    def a4_regime_1d_prefixed(self) -> tuple[str, ...]:
        return tuple(f"ctx_1d_{c}" for c in self.a4_regime_1d_asof_raw)

    @property
    def all_1h_feature_columns(self) -> tuple[str, ...]:
        return (
            self.a1_price_only
            + self.a2_volume_liquidity
            + self.a3a_core_derivatives
            + self.a3b_oi_ratios_conditional
            + self.a4_regime_1h
            + self.a4_cross_asset_non_btc
        )

    @property
    def projected_1h_columns(self) -> tuple[str, ...]:
        identity = (
            "venue",
            "market_type",
            "symbol",
            "frame",
            "bar_source",
            "open_ms",
            "close_ms",
            "available_ms",
            "bar_width_ms",
        )
        aux_clocks = tuple(
            col
            for pfx in AUX_CLOCK_PREFIXES
            for col in (f"{pfx}_is_available", f"{pfx}_age_ms")
        )
        return identity + aux_clocks + self.all_1h_feature_columns


@dataclass(frozen=True, slots=True)
class FeasibilityThresholds:
    """Canonical pre-count ML-02A feasibility floors (M02 / M03)."""

    rho_overlap_floor: float = 0.50
    min_n_eff_train_f1_t1b: float = 160.0
    min_n_raw_train_f1_t1b: int = 250
    min_n_eff_train_f1_t1a: float = 120.0
    min_n_raw_train_f1_t1a: int = 170
    min_n_eff_train_f1_t1s_conditional: float = 80.0
    min_n_raw_train_f1_t1s_conditional: int = 110
    min_n_eff_val_aggregate: float = 120.0
    min_active_val_folds_ge_15_blocks: int = 3
    min_active_blocks_for_strong_fold: int = 15
    min_active_blocks_every_val_fold: int = 5
    min_symbols_ge_15pct_active_blocks: int = 2
    min_symbol_active_block_share: float = 0.15
    min_event_coverage_a1_a2: float = 0.98
    min_event_coverage_a3a: float = 0.95
    min_event_coverage_a3b_per_train_fold: float = 0.75
    min_event_coverage_a4_applicable: float = 0.95
    isna_flag_min_missingness: float = 0.01
    isna_flag_max_missingness: float = 0.25
    specialist_min_n_eff_train_f1: float = 80.0
    specialist_min_n_eff_val: float = 60.0


# ---------------------------------------------------------------------------
# M04 Classifier vs Continuous Ridge Decision Contract
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EstimatorDecisionResult:
    """Outcome of the predeclared Fold-1 training-only classifier vs Ridge switch rule (M04)."""

    selected_estimator_id: Literal["M_TIER1_ENET_LOGISTIC", "M_TIER1_RIDGE_NET_R"]
    switch_triggered: bool
    switch_reasons: tuple[str, ...]
    outputs_valid_probability: bool
    brier_skill_applicable: bool
    brier_skill_status: Literal["APPLICABLE_DIAGNOSTIC", "NOT_APPLICABLE_CONTINUOUS_RANKER"]
    primary_scoring_metric: str
    evaluated_strictly_on: Literal["FOLD_1_TRAINING_SPLIT_ONLY"] = "FOLD_1_TRAINING_SPLIT_ONLY"

    def as_dict(self) -> dict[str, Any]:
        return {
            "selected_estimator_id": self.selected_estimator_id,
            "switch_triggered": self.switch_triggered,
            "switch_reasons": list(self.switch_reasons),
            "outputs_valid_probability": self.outputs_valid_probability,
            "brier_skill_applicable": self.brier_skill_applicable,
            "brier_skill_status": self.brier_skill_status,
            "primary_scoring_metric": self.primary_scoring_metric,
            "evaluated_strictly_on": self.evaluated_strictly_on,
        }


def resolve_estimator_mode(
    *,
    train_f1_pos_rate: float,
    inner_cv_oof_platt_slope_f1: float,
    min_minority_class_rate: float = 0.15,
) -> EstimatorDecisionResult:
    """Resolve primary estimator strictly from Fold-1 training statistics (zero outer-val peeking).

    Implements M04:
      - Default: M_TIER1_ENET_LOGISTIC (Platt-calibrated probability -> Brier diagnostic valid).
      - Switch to M_TIER1_RIDGE_NET_R if minority class rate < 0.15 OR Platt slope <= 0.0.
      - Under Ridge, Brier Skill Score is strictly NOT_APPLICABLE_CONTINUOUS_RANKER.
    """
    if not (0.0 <= train_f1_pos_rate <= 1.0):
        raise ResearchError(f"train_f1_pos_rate must lie in [0, 1], got {train_f1_pos_rate}")
    if not math.isfinite(inner_cv_oof_platt_slope_f1):
        raise ResearchError("inner_cv_oof_platt_slope_f1 must be finite")

    minority_rate = min(train_f1_pos_rate, 1.0 - train_f1_pos_rate)
    reasons: list[str] = []
    if minority_rate < min_minority_class_rate:
        reasons.append(
            f"minority_class_rate_below_floor:{minority_rate:.4f}<{min_minority_class_rate:.2f}"
        )
    if inner_cv_oof_platt_slope_f1 <= 0.0:
        reasons.append(f"non_positive_inner_cv_platt_slope:{inner_cv_oof_platt_slope_f1:.6f}<=0.0")

    if reasons:
        return EstimatorDecisionResult(
            selected_estimator_id="M_TIER1_RIDGE_NET_R",
            switch_triggered=True,
            switch_reasons=tuple(reasons),
            outputs_valid_probability=False,
            brier_skill_applicable=False,
            brier_skill_status="NOT_APPLICABLE_CONTINUOUS_RANKER",
            primary_scoring_metric="PAIRED_DAILY_MTM_NET_R_LIFT_AND_CONTINUOUS_RANK_SPREAD",
        )
    return EstimatorDecisionResult(
        selected_estimator_id="M_TIER1_ENET_LOGISTIC",
        switch_triggered=False,
        switch_reasons=(),
        outputs_valid_probability=True,
        brier_skill_applicable=True,
        brier_skill_status="APPLICABLE_DIAGNOSTIC",
        primary_scoring_metric="PAIRED_DAILY_MTM_NET_R_LIFT_AND_CALIBRATED_EV",
    )


# ---------------------------------------------------------------------------
# Feature Store & Consumed Partition Seal Verification
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StoreSealVerification:
    """Receipt verifying feature store manifest, content/registry/source hashes, and consumed files."""

    store_root: str
    manifest_sha256: str
    reproducible_content_hash: str
    registry_hash: str
    source_manifest_sha256: str | None
    total_store_partitions: int
    total_store_rows: int
    consumed_partitions_checked: int
    consumed_bytes_checked: int
    consumed_rows_declared: int
    checksum_mismatches: int
    boundary_violations: int
    passed: bool
    failure_reasons: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "store_root": self.store_root,
            "manifest_sha256": self.manifest_sha256,
            "reproducible_content_hash": self.reproducible_content_hash,
            "registry_hash": self.registry_hash,
            "source_manifest_sha256": self.source_manifest_sha256,
            "total_store_partitions": self.total_store_partitions,
            "total_store_rows": self.total_store_rows,
            "consumed_partitions_checked": self.consumed_partitions_checked,
            "consumed_bytes_checked": self.consumed_bytes_checked,
            "consumed_rows_declared": self.consumed_rows_declared,
            "checksum_mismatches": self.checksum_mismatches,
            "boundary_violations": self.boundary_violations,
            "passed": self.passed,
            "failure_reasons": list(self.failure_reasons),
        }


def verify_store_and_consumed_partitions(
    store_root: Path | str,
    *,
    symbols: Sequence[str] = PRIMARY_SYMBOLS,
    frames: Sequence[str] = ("1h", "4h", "1d"),
    venue: str = "binance",
    market_type: str = "perp",
    expected_manifest_sha256: str | None = EXPECTED_STORE_MANIFEST_SHA256,
    expected_content_hash: str | None = EXPECTED_STORE_CONTENT_HASH,
    expected_registry_hash: str | None = EXPECTED_REGISTRY_HASH,
    expected_source_manifest_sha256: str | None = EXPECTED_SOURCE_MANIFEST_SHA256,
    verify_consumed_partition_sha256: bool = True,
) -> StoreSealVerification:
    """Verify v2 feature store seals and stream-hash every actual consumed Parquet partition."""
    root = local_path(store_root)
    if any("holdout" in p.casefold() for p in root.parts):
        raise ResearchError(f"Holdout path prohibited: {root}")
    manifest_path = root / "feature_store_manifest.json"
    if not manifest_path.is_file():
        raise ResearchError(f"Feature store manifest missing: {manifest_path}")

    actual_manifest_sha, _ = stream_file_sha256(manifest_path)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    actual_content_hash = str(manifest.get("reproducible_content_hash", ""))
    actual_registry_hash = str(manifest.get("registry_hash", ""))
    src_pin = manifest.get("source_manifest_pin") or {}
    actual_source_sha = src_pin.get("source_manifest_sha256")
    total_partitions = int(manifest.get("partition_count", len(manifest.get("partitions", ()))))
    total_rows = int(manifest.get("total_rows", 0))

    failures: list[str] = []
    if expected_manifest_sha256 and actual_manifest_sha != expected_manifest_sha256:
        failures.append(
            f"manifest_sha256_mismatch:{actual_manifest_sha}!={expected_manifest_sha256}"
        )
    if expected_content_hash and actual_content_hash != expected_content_hash:
        failures.append(
            f"content_hash_mismatch:{actual_content_hash}!={expected_content_hash}"
        )
    if expected_registry_hash and actual_registry_hash != expected_registry_hash:
        failures.append(
            f"registry_hash_mismatch:{actual_registry_hash}!={expected_registry_hash}"
        )
    if expected_source_manifest_sha256 and actual_source_sha != expected_source_manifest_sha256:
        failures.append(
            f"source_manifest_sha256_mismatch:{actual_source_sha}!={expected_source_manifest_sha256}"
        )

    sym_set = {s.upper() for s in symbols}
    frame_set = set(frames)
    cutoff = research_holdout_start_ms()
    consumed_count = 0
    consumed_bytes = 0
    consumed_rows = 0
    mismatches = 0
    boundary_violations = 0

    for entry in manifest.get("partitions", ()):
        if entry.get("venue") != venue or entry.get("market_type") != market_type:
            continue
        if str(entry.get("symbol", "")).upper() not in sym_set:
            continue
        if str(entry.get("frame", "")) not in frame_set:
            continue

        p_start = int(entry["period_start_ms"])
        p_end = int(entry["period_end_ms"])
        obs_end = int(entry.get("observed_end_ms", p_end - 1))
        if p_start >= cutoff or obs_end >= cutoff:
            boundary_violations += 1
            failures.append(
                f"holdout_boundary_violation:{entry.get('relative_path')}:obs_end={obs_end}"
            )
            continue

        part_path = root / entry["relative_path"]
        if not part_path.is_file():
            mismatches += 1
            failures.append(f"missing_partition_file:{entry.get('relative_path')}")
            continue

        consumed_count += 1
        consumed_rows += int(entry.get("rows", 0))
        if verify_consumed_partition_sha256:
            file_sha, n_bytes = stream_file_sha256(part_path)
            consumed_bytes += n_bytes
            expected_sha = str(entry.get("sha256", "")).strip().lower()
            if file_sha != expected_sha:
                mismatches += 1
                failures.append(
                    f"partition_sha256_mismatch:{entry.get('relative_path')}:{file_sha}!={expected_sha}"
                )
        else:
            consumed_bytes += int(entry.get("file_bytes", part_path.stat().st_size))

    return StoreSealVerification(
        store_root=str(root),
        manifest_sha256=actual_manifest_sha,
        reproducible_content_hash=actual_content_hash,
        registry_hash=actual_registry_hash,
        source_manifest_sha256=None if actual_source_sha is None else str(actual_source_sha),
        total_store_partitions=total_partitions,
        total_store_rows=total_rows,
        consumed_partitions_checked=consumed_count,
        consumed_bytes_checked=consumed_bytes,
        consumed_rows_declared=consumed_rows,
        checksum_mismatches=mismatches,
        boundary_violations=boundary_violations,
        passed=len(failures) == 0 and consumed_count > 0,
        failure_reasons=tuple(failures),
    )
