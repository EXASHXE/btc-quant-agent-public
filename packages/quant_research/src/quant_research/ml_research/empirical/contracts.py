"""Numeric contracts for causal execution replay and model evaluation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from ..._common import DAY, HOUR, MINUTE, D

HOLDOUT_CUTOFF_MS: int = 1777593600000  # 2026-05-01T00:00:00Z
EXEC_FRAME_MS: int = 5 * MINUTE
MAX_HOLD_MS: int = DAY
PURGE_ENTRY_MS: int = 48 * HOUR
PRIMARY_SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")

FROZEN_ADMITTED_MISSINGNESS_FLAGS: tuple[str, ...] = (
    "isna_global_ls_log_ratio",
    "isna_taker_ls_vol_log_ratio",
    "isna_crowding_overlay_score",
    "isna_ctx_1d_vol_overlay_code",
)

# Frozen model tier T1_B_PARTIAL_POOL_SLOPES budgets
T1B_MAX_BASE_FEATURES: int = 10
T1B_MAX_INTERACT_FEATURES: int = 4
T1B_ASSET_DEVIATION_GAMMA: float = 0.5
T1B_MAX_MISSINGNESS_FLAGS: int = 4
T1B_MAX_NOMINAL_PARAMS: int = 25
T1B_EFF_DOF_BUDGET: float = 16.0
COLLINEARITY_PRUNE_ABS_CORR: float = 0.90
MIN_TRAIN_SELECTION_RATE: float = 0.25

# Frozen Elastic Net / Ridge hyperparameter grids
ENET_L1_RATIO_GRID: tuple[float, ...] = (0.0, 0.25, 0.5)
ENET_C_GRID: tuple[float, ...] = (0.01, 0.05, 0.2, 1.0)
RIDGE_ALPHA_GRID: tuple[float, ...] = (1.0, 10.0, 100.0, 500.0)
SWITCH_MINORITY_CLASS_MIN: float = 0.15

K_DIAGNOSTIC_VARIANTS: int = 5  # Additional non-selectable variants in conservative DSR

# Binance USD-M perpetual PRICE_FILTER tick sizes
CANONICAL_TICK_SIZES: Mapping[str, Decimal] = {
    "BTCUSDT": D("0.1"),
    "ETHUSDT": D("0.01"),
    "SOLUSDT": D("0.01"),
    "LINKUSDT": D("0.001"),
}

# Frozen risk & exit constants (EXIT_A_FIXED_TB_24H)
RISK_FLOOR_PCT: Decimal = D("0.0120")  # 120 bps floor
RISK_ATR_MULT: Decimal = D("2.0")
EXIT_A_TAKE_PROFIT_R: Decimal = D("2.0")
PRIMARY_EXIT_ID = "EXIT_A_FIXED_TB_24H"
SECONDARY_EXIT_ID = "EXIT_B_STAGED_TRAIL_48H"
EXIT_A_MAX_HOLD_BARS_5M: int = MAX_HOLD_MS // EXEC_FRAME_MS
EXIT_B_MAX_HOLD_BARS_5M: int = 576  # 48h diagnostic only
MTM_CONSERVATION_TOL: float = 1e-12
AMBIGUOUS_TIE_WARNING_THRESHOLD: float = 0.10


# ---------------------------------------------------------------------------
# Cost & Funding Scenarios S1..S7 (BAR_MODELED_REPLAY)
# ---------------------------------------------------------------------------

FundingMode = Literal["SIGNED_1X", "ADVERSE_ONLY_1X", "ADVERSE_ONLY_1_5X"]
GateRole = Literal["PRIMARY_MANDATORY", "MANDATORY_POSITIVE", "DIAGNOSTIC"]


@dataclass(frozen=True, slots=True)
class ExecutionScenarioSpec:
    """Frozen modeled execution cost and funding stress scenario (S1..S7)."""

    scenario_id: str
    rt_bps: float
    fee_side_bps: float
    slip_side_bps: float
    funding_mode: FundingMode
    gate_role: GateRole
    entry_delay_bars_5m: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.scenario_id,
            "rt_bps": str(self.rt_bps),
            "fee_side_bps": str(self.fee_side_bps),
            "slip_side_bps": str(self.slip_side_bps),
            "funding_mode": self.funding_mode,
            "gate_role": self.gate_role,
            "entry_delay_bars_5m": self.entry_delay_bars_5m,
        }


FROZEN_SCENARIOS: tuple[ExecutionScenarioSpec, ...] = (
    ExecutionScenarioSpec("S1_BASE", 13.0, 5.0, 1.5, "SIGNED_1X", "PRIMARY_MANDATORY", 0),
    ExecutionScenarioSpec("S2_FRIC_1_5X", 19.5, 7.5, 2.25, "SIGNED_1X", "MANDATORY_POSITIVE", 0),
    ExecutionScenarioSpec("S3_FRIC_2_0X", 26.0, 10.0, 3.0, "SIGNED_1X", "DIAGNOSTIC", 0),
    ExecutionScenarioSpec("S4_TIER3", 18.0, 5.0, 4.0, "SIGNED_1X", "DIAGNOSTIC", 0),
    ExecutionScenarioSpec(
        "S5_ADVERSE_FUNDING_1X", 13.0, 5.0, 1.5, "ADVERSE_ONLY_1X", "MANDATORY_POSITIVE", 0
    ),
    ExecutionScenarioSpec(
        "S6_COMBINED_STRESS", 19.5, 7.5, 2.25, "ADVERSE_ONLY_1_5X", "DIAGNOSTIC", 0
    ),
    ExecutionScenarioSpec("S7_DELAY_5M", 13.0, 5.0, 1.5, "SIGNED_1X", "DIAGNOSTIC", 1),
)

SCENARIO_BY_ID: Mapping[str, ExecutionScenarioSpec] = {s.scenario_id: s for s in FROZEN_SCENARIOS}


# ---------------------------------------------------------------------------
# Canonical Gate & Validity Contracts (Layer 1 & Layer 2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PilotDecisionThresholds:
    """Validity and economic decision thresholds."""

    max_holdout_reads: int = 0
    mtm_conservation_abs_diff_lt: float = MTM_CONSERVATION_TOL
    min_realized_val_folds_ge_10_blocks: int = 3
    min_selected_blocks_per_realized_fold: int = 10
    max_ambiguous_tie_rate: float = AMBIGUOUS_TIE_WARNING_THRESHOLD

    g1_base_s1_mean_net_r_min: float = 0.05
    g2_s2_mean_net_r_gt: float = 0.0
    g2_s5_mean_net_r_gt: float = 0.0
    g3_diff_c0_mean_gt: float = 0.0
    g3_diff_c0_boot14d_p_max: float = 0.10
    g4_diff_c1_mean_gt: float = 0.0
    g5_min_positive_val_folds: int = 3
    g5_min_positive_symbols: int = 2
    g5_l1bwo_mean_net_r_gt: float = 0.0
    g6_standalone_max_dd_r_fallback_max: float = 15.0
