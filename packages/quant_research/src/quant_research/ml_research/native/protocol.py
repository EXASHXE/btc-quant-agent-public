"""Frozen protocol contract, source pins, fold schedule, and feature taxonomy for QNET_4H_24H_V1.

Implements the immutable ML-03A contracts (R1.0, R1.1, R1.2, R1.2.1) with deep structural
immutability (tuples, frozensets, MappingProxyType). Contains zero empirical data, zero
trial reservations, and zero authorization to read outcomes or Holdout data.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal

PROTOCOL_ID = "QNET_4H_24H_V1"
PILOT_ID = "ML-NATIVE-PILOT-01"
TRACK_ID = "ML-NATIVE-DISCOVERY-01"
EVIDENCE_CLASSIFICATION = "EXPOSED_DEV_PURGED_CV_NOT_FRESH_OOS"

# Core universe and extension boundaries (R1.1 §2)
VENUE = "binance"
MARKET_TYPE = "perp"
CORE_SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
SECONDARY_EXTENSION_SYMBOLS: tuple[str, ...] = ("LINKUSDT",)
EXCLUDED_SYMBOLS: tuple[str, ...] = ("HYPEUSDT",)

# Fixed UTC clock, horizon, purge, embargo, and holdout boundary (R1.1 §3-§4)
DECISION_FRAME = "4h"
CONTEXT_FRAME = "1d"
EXECUTION_FRAME = "5m"
BAR_4H_MS = 14_400_000
BAR_5M_MS = 300_000
BAR_1D_MS = 86_400_000
HORIZON_HOURS = 24
HORIZON_MS = 86_400_000
HORIZON_BARS_4H = 6
HORIZON_BARS_5M = 288
PURGE_HOURS = 28
PURGE_MS = 100_800_000
EMBARGO_HOURS = 24
EMBARGO_MS = 86_400_000

CANONICAL_WARMUP_START_MS = 1_638_316_800_000  # 2021-12-01T00:00:00Z
CANONICAL_DOMAIN_START_MS = 1_640_995_200_000  # 2022-01-01T00:00:00Z
CANONICAL_HOLDOUT_CUTOFF_MS = 1_777_593_600_000  # 2026-05-01T00:00:00Z
CANONICAL_LAST_PRE_CUTOFF_5M_CLOSE_MS = 1_777_593_300_000  # 2026-04-30T23:55:00Z

EXPECTED_FOLDS: tuple[str, ...] = ("F1", "F2", "F3", "F4", "F5")
PRE_V15_WF_FOLDS: tuple[str, ...] = ("F1", "F2")
V15_WF_FOLDS: tuple[str, ...] = ("F3", "F4", "F5")

CANONICAL_EXPECTED_FOLD_COUNTS = MappingProxyType(
    {
        "F1": 2736,
        "F2": 2754,
        "F3": 3258,
        "F4": 3312,
        "F5": 3240,
    }
)
CANONICAL_EXPECTED_TOTAL = 15_300
CANONICAL_EXPECTED_TOTAL_UNIQUENESS_MASS = 850.0 + (5.0 / 6.0)
CANONICAL_TAIL_FRACTION = 0.20

# Frozen immutable contract & feature-store source pins
EVIDENCE_ROOT = Path("/root/workspace/quant/evidence")
R1_0_DIR = EVIDENCE_ROOT / "PKG-V15-ML03A-NATIVE-DISCOVERY-DESIGN-20261209"
R1_1_DIR = EVIDENCE_ROOT / "PKG-V15-ML03A-PREREG-R1-1-20261209"
R1_2_DIR = EVIDENCE_ROOT / "PKG-V15-ML03A-GATE2-CONTRACT-R1-2-20261209"
R1_2_1_DIR = EVIDENCE_ROOT / "PKG-V15-ML03A-GATE2-CONTRACT-R1-2-1-20261209"

R1_1_JSON_PATH = R1_1_DIR / "ml03_pilot_preregistration_draft_r1_1.json"
R1_2_JSON_PATH = R1_2_DIR / "ml03_gate2_contract_amendment_r1_2.json"
R1_2_1_JSON_PATH = R1_2_1_DIR / "ml03_gate2_validator_integrity_r1_2_1.json"
R1_2_1_VALIDATOR_PATH = R1_2_1_DIR / "validate_r1_2_1_gate2.py"

FEATURE_STORE_ROOT = Path("/root/workspace/quant/data/active/hybrid_ml_features/v2")
FEATURE_STORE_MANIFEST_PATH = FEATURE_STORE_ROOT / "feature_store_manifest.json"
FEATURE_REGISTRY_MANIFEST_PATH = FEATURE_STORE_ROOT / "feature_registry_manifest.json"

FROZEN_SOURCE_PINS = MappingProxyType(
    {
        "local_base_commit": "fc1db6817dbf2c81453041db888d48cd0c66d7aa",
        "r1_1_prereg_json_sha256": (
            "922289cbb96e69bd06c91a4daba21ef55dcbe35a8781628ef6499fec5f7b9be5"
        ),
        "r1_2_amendment_json_sha256": (
            "e5492490f804508d96295639749298383d0b1c4a78e7a640971ec4f8d9742e73"
        ),
        "r1_2_1_contract_json_sha256": (
            "1cdc9144bdc18056f4d84ebf8b0f56625f2db4cce40ad92527886db74172cb66"
        ),
        "r1_2_1_validator_py_sha256": (
            "48ce2f59d0e9d9d73c67841540fae124fdc8ae6585e86982f8f6a8860879eb6e"
        ),
        "feature_store_manifest_sha256": (
            "bc2a3cc48ed30a8350dce35889cf995f87978bc1ad509b5bc3d90577692dad44"
        ),
        "feature_store_reproducible_content_hash": (
            "17ee3d63b8760d5759b850668aa723f43f14e52abc7903b3b0dc64d1d7fd7a03"
        ),
        "feature_registry_manifest_sha256": (
            "bebe0e6f5cf4d0c656f8ddef15d94068db5b3967c57170d236f639dda7a144de"
        ),
        "feature_registry_hash": (
            "645dca17ac1c1cd2618a1a4ab07770a1e92a6d225fec569fc061abeed1a0d80c"
        ),
        "source_inventory_sha256": (
            "904f968d90e9ab4fa2a836cc2d504c5e55bda5e4c1032d155dd52ffd6afcb4fe"
        ),
    }
)


@dataclass(frozen=True, slots=True)
class CanonicalFoldSpec:
    """Immutable full train/validation specification for one outer purged walk-forward fold."""

    fold: str
    v15_wf_exposure: Literal["PRE_V15_WF", "V15_WF_OVERLAP"]
    train_start_ms: int
    train_end_exclusive_ms: int
    train_bars_per_symbol: int
    val_start_ms: int
    val_end_exclusive_ms: int
    val_evaluable_end_exclusive_ms: int
    expected_bars_per_symbol: int
    right_censored_4h_bars: int

    @property
    def expected_core_events(self) -> int:
        return self.expected_bars_per_symbol * len(CORE_SYMBOLS)


CANONICAL_FOLD_SPECS: tuple[CanonicalFoldSpec, ...] = (
    CanonicalFoldSpec(
        fold="F1",
        v15_wf_exposure="PRE_V15_WF",
        train_start_ms=1_640_995_200_000,
        train_end_exclusive_ms=1_703_966_400_000,
        train_bars_per_symbol=4373,
        val_start_ms=1_704_067_200_000,
        val_end_exclusive_ms=1_717_200_000_000,
        val_evaluable_end_exclusive_ms=1_717_200_000_000,
        expected_bars_per_symbol=912,
        right_censored_4h_bars=0,
    ),
    CanonicalFoldSpec(
        fold="F2",
        v15_wf_exposure="PRE_V15_WF",
        train_start_ms=1_640_995_200_000,
        train_end_exclusive_ms=1_717_099_200_000,
        train_bars_per_symbol=5285,
        val_start_ms=1_717_200_000_000,
        val_end_exclusive_ms=1_730_419_200_000,
        val_evaluable_end_exclusive_ms=1_730_419_200_000,
        expected_bars_per_symbol=918,
        right_censored_4h_bars=0,
    ),
    CanonicalFoldSpec(
        fold="F3",
        v15_wf_exposure="V15_WF_OVERLAP",
        train_start_ms=1_640_995_200_000,
        train_end_exclusive_ms=1_730_318_400_000,
        train_bars_per_symbol=6203,
        val_start_ms=1_730_419_200_000,
        val_end_exclusive_ms=1_746_057_600_000,
        val_evaluable_end_exclusive_ms=1_746_057_600_000,
        expected_bars_per_symbol=1086,
        right_censored_4h_bars=0,
    ),
    CanonicalFoldSpec(
        fold="F4",
        v15_wf_exposure="V15_WF_OVERLAP",
        train_start_ms=1_640_995_200_000,
        train_end_exclusive_ms=1_745_956_800_000,
        train_bars_per_symbol=7289,
        val_start_ms=1_746_057_600_000,
        val_end_exclusive_ms=1_761_955_200_000,
        val_evaluable_end_exclusive_ms=1_761_955_200_000,
        expected_bars_per_symbol=1104,
        right_censored_4h_bars=0,
    ),
    CanonicalFoldSpec(
        fold="F5",
        v15_wf_exposure="V15_WF_OVERLAP",
        train_start_ms=1_640_995_200_000,
        train_end_exclusive_ms=1_761_854_400_000,
        train_bars_per_symbol=8393,
        val_start_ms=1_761_955_200_000,
        val_end_exclusive_ms=1_777_593_600_000,
        val_evaluable_end_exclusive_ms=1_777_507_200_000,
        expected_bars_per_symbol=1080,
        right_censored_4h_bars=6,
    ),
)

CANONICAL_FOLD_SPECS_BY_NAME = MappingProxyType({s.fold: s for s in CANONICAL_FOLD_SPECS})

# Exact 65/65 feature registry partition (R1.1 §2)
EXCLUDED_FEATURES: tuple[str, ...] = (
    "top_trader_ls_log_ratio",
    "top_trader_acct_ls_log_ratio",
    "funding_skew_bar_6_30_bps",
    "avg_ticket_usdt",
    "bar_signed_quote_flow",
    "funding_event_rate_bps",
    "funding_event_skew_6_30_bps",
    "funding_value_available",
)

A1_FEATURES: tuple[str, ...] = (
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

A2_ADD_FEATURES: tuple[str, ...] = (
    "rel_quote_volume_20",
    "rel_trade_count_20",
    "avg_ticket_usdt_rel_20",
    "taker_buy_imbalance",
    "cvd_quote_norm_20",
    "amihud_illiquidity_20",
)

A3_ADD_FEATURES: tuple[str, ...] = (
    "perp_spot_basis_bps",
    "perp_spot_basis_change_6_bps",
    "mark_index_basis_bps",
    "premium_index_bps",
    "funding_event_carry_bps_day",
    "funding_event_carry_skew_6_30_bps_day",
    "funding_event_interval_hours",
    "funding_event_window_ready",
    "oi_log_change_1",
    "oi_log_change_6",
    "oi_to_quote_vol_20",
    "price_oi_interaction_6",
    "funding_oi_crowding_6",
    "global_ls_log_ratio",
    "taker_ls_vol_log_ratio",
)

A3_MISSINGNESS_SOURCE_FEATURES: tuple[str, ...] = (
    "global_ls_log_ratio",
    "taker_ls_vol_log_ratio",
)

A3_MISSINGNESS_INDICATORS: tuple[str, ...] = (
    "isna_global_ls_log_ratio",
    "isna_taker_ls_vol_log_ratio",
)

A4_REGIME_4H_FEATURES: tuple[str, ...] = (
    "vol_regime_pct_rank_30",
    "trend_efficiency_20",
    "regime_state_code",
    "vol_overlay_code",
    "liquidity_overlay_pct_rank_30",
    "crowding_overlay_score",
    "asset_scale_log_qvol_30",
    "asset_vol_baseline_60",
)

A4_REGIME_1D_ASOF_RAW_FEATURES: tuple[str, ...] = (
    "regime_state_code",
    "trend_efficiency_20",
    "ema_slope_20_atr",
    "vol_overlay_code",
)

A4_REGIME_1D_ASOF_FEATURES: tuple[str, ...] = tuple(
    f"d1_{col}" for col in A4_REGIME_1D_ASOF_RAW_FEATURES
)

A4_CROSS_ASSET_4H_NON_BTC_GATED: tuple[str, ...] = (
    "rel_return_vs_btc_6",
    "rel_return_vs_btc_24",
    "rolling_corr_btc_24",
    "rolling_beta_btc_24",
    "btc_residual_return_24",
    "btc_context_ret_6",
    "btc_context_vol_24",
)

INCLUDED_4H_FEATURES: tuple[str, ...] = (
    A1_FEATURES
    + A2_ADD_FEATURES
    + A3_ADD_FEATURES
    + A4_REGIME_4H_FEATURES
    + A4_CROSS_ASSET_4H_NON_BTC_GATED
)

ALL_REGISTERED_FEATURES_PARTITION: frozenset[str] = frozenset(INCLUDED_4H_FEATURES) | frozenset(
    EXCLUDED_FEATURES
)

# Priority order for deterministic collinearity pruning (higher priority kept when |r| > 0.90)
# Cross-domain key representatives ordered first so all 4 domains retain representation.
DOMAIN_PRIORITY_REPRESENTATIVES: tuple[str, ...] = (
    "ema_slope_20_atr",
    "realized_vol_24h_equiv",
    "taker_buy_imbalance",
    "funding_event_carry_bps_day",
    "oi_log_change_6",
    "crowding_overlay_score",
    "log_return_4",
    "cvd_quote_norm_20",
    "perp_spot_basis_bps",
    "trend_efficiency_20",
    "d1_ema_slope_20_atr",
    "rel_return_vs_btc_24",
    "vol_compression_ratio_6_60",
    "funding_oi_crowding_6",
)

# Exact 6 key features for hierarchical partial pooling deviations (0.5 * 1[s=k] * X_key_6)
PARTIAL_POOLING_KEY_FEATURES: tuple[str, ...] = (
    "ema_slope_20_atr",
    "realized_vol_24h_equiv",
    "taker_buy_imbalance",
    "funding_event_carry_bps_day",
    "oi_log_change_6",
    "crowding_overlay_score",
)

ABLATION_RUNG_FEATURES = MappingProxyType(
    {
        "A1": A1_FEATURES,
        "A2": A1_FEATURES + A2_ADD_FEATURES,
        "A3": A1_FEATURES + A2_ADD_FEATURES + A3_ADD_FEATURES,
        "A4_CORE": INCLUDED_4H_FEATURES + A4_REGIME_1D_ASOF_FEATURES,
    }
)

# Frozen model, target, action, exit, and stress constants (R1.1 §5-§6)
TARGET_SIGMA_FLOOR = 0.0100
TARGET_TRAIN_WINSOR_BOUNDS: tuple[float, float] = (-5.0, 5.0)
OVERLAP_SAMPLE_WEIGHT = 1.0 / 6.0
PARTIAL_POOLING_DEVIATION_SCALE = 0.5
COLLINEARITY_ABS_CORR_MAX = 0.90
MAX_EFFECTIVE_FEATURES_P_EFF = 14
FEATURE_WINSOR_QUANTILES: tuple[float, float] = (0.01, 0.99)
INNER_CV_FOLDS = 3

RIDGE_ALPHAS: tuple[float, ...] = (10.0, 50.0, 200.0, 1000.0)
QUANTILE_LEVELS: tuple[float, ...] = (0.20, 0.50, 0.80)
QUANTILE_ALPHAS: tuple[float, ...] = (0.005, 0.02, 0.05, 0.15)
QUANTILE_SOLVER = "highs"

BASE_COST_RT = 0.0013  # 13.0 bps
HURDLE_GRID_SIGMA: tuple[float, ...] = (0.02, 0.05, 0.10, 0.15, 0.20)
MIN_TRAIN_ACTIVE_DAY_COVERAGE = 0.15
TAIL_ASYMMETRY_MIN_RATIO = 1.0
TAIL_ASYMMETRY_DENOM_FLOOR = 0.25
DOWNSIDE_ADVERSE_FLOOR = 0.50
DOWNSIDE_SIZING_CLIP_R: tuple[float, float] = (0.50, 1.00)
MAX_SYMBOL_RISK_R = 1.0
MAX_PORTFOLIO_GROSS_RISK_R = 3.0

EXIT_PRIMARY_ID = "EXIT_ML3_TB_24H"
EXIT_DIAG_TIME_ID = "EXIT_ML3_TIME_24H_DIAG"
STOP_DIST_VOL_MULT = 1.5
STOP_DIST_FLOOR = 0.0120  # 120 bps
HARD_STOP_R = -1.0
TAKE_PROFIT_R = 2.0
TIME_DIAG_CATASTROPHE_STOP_R = -1.5
EARLY_FLIP_HYSTERESIS_MULT = 1.5
AMBIGUOUS_TIE_WARNING_THRESHOLD = 0.10

# Decision thresholds (R1.1 §9)
MIN_TOTAL_ACTIVE_DISJOINT_DAYS = 30
MIN_FOLD_ACTIVE_DAYS = 5
MAX_LOW_ACTIVITY_FOLDS_EXCLUSIVE = 2
DAILY_MTM_CONSERVATION_TOL = 1e-12
BOOT_14D_ONE_SIDED_P_MAX = 0.10
MAX_MARKED_DD_R = 12.0
MIN_POSITIVE_PRE_V15_WF_FOLDS = 1
MIN_POSITIVE_V15_WF_FOLDS = 2


@dataclass(frozen=True, slots=True)
class StressScenarioSpec:
    """Frozen modeled cost and funding stress scenario (R1.1 §5)."""

    scenario_id: str
    rt_bps: float
    fee_side_bps: float
    slip_side_bps: float
    funding_mode: Literal["SIGNED_1X", "ADVERSE_ONLY_1X", "ADVERSE_ONLY_1_5X"]
    entry_delay_bars_5m: int
    gate_role: Literal["PRIMARY", "MANDATORY_POSITIVE", "DIAGNOSTIC"]

    @property
    def side_cost_rate(self) -> float:
        return (self.fee_side_bps + self.slip_side_bps) * 1e-4

    @property
    def rt_cost_rate(self) -> float:
        return self.rt_bps * 1e-4


STRESS_SCENARIOS: tuple[StressScenarioSpec, ...] = (
    StressScenarioSpec("S1_BASE", 13.0, 5.0, 1.50, "SIGNED_1X", 0, "PRIMARY"),
    StressScenarioSpec("S2_FRIC_1_5X", 19.5, 7.5, 2.25, "SIGNED_1X", 0, "MANDATORY_POSITIVE"),
    StressScenarioSpec("S3_FRIC_2_0X", 26.0, 10.0, 3.00, "SIGNED_1X", 0, "DIAGNOSTIC"),
    StressScenarioSpec("S4_TIER3", 18.0, 5.0, 4.00, "SIGNED_1X", 0, "DIAGNOSTIC"),
    StressScenarioSpec(
        "S5_ADVERSE_FUNDING_1X", 13.0, 5.0, 1.50, "ADVERSE_ONLY_1X", 0, "MANDATORY_POSITIVE"
    ),
    StressScenarioSpec("S6_COMBINED_STRESS", 19.5, 7.5, 2.25, "ADVERSE_ONLY_1_5X", 0, "DIAGNOSTIC"),
    StressScenarioSpec("S7_DELAY_5M", 13.0, 5.0, 1.50, "SIGNED_1X", 1, "DIAGNOSTIC"),
)

STRESS_SCENARIOS_BY_ID = MappingProxyType({s.scenario_id: s for s in STRESS_SCENARIOS})


def sha256_file(path: Path | str, *, chunk_bytes: int = 1 << 20) -> str:
    """Compute streaming SHA-256 hex digest of a file."""
    target = Path(path)
    h = hashlib.sha256()
    with target.open("rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_bytes), b""):
            h.update(chunk)
    return h.hexdigest()


# Self-check immutable partition cardinality at import time
assert len(INCLUDED_4H_FEATURES) == 57
assert len(EXCLUDED_FEATURES) == 8
assert len(ALL_REGISTERED_FEATURES_PARTITION) == 65
assert set(INCLUDED_4H_FEATURES).isdisjoint(set(EXCLUDED_FEATURES))
assert sum(s.expected_core_events for s in CANONICAL_FOLD_SPECS) == CANONICAL_EXPECTED_TOTAL
