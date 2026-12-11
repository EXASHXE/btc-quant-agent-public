"""Frozen ML-PILOT-01 empirical contracts, immutable pins, cost scenarios, and pre-outcome digests."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from ..._common import DAY, HOUR, MINUTE, D, ResearchError, digest, jsonable
from ...exp0_admission import domain_digest
from ..feasibility.contracts import (
    CANONICAL_FOLDS,
    CV_START_MS,
    EMBARGO_MS,
    EXEC_FRAME_MS,
    EXPECTED_REGISTRY_HASH,
    EXPECTED_SOURCE_MANIFEST_SHA256,
    EXPECTED_STORE_CONTENT_HASH,
    EXPECTED_STORE_MANIFEST_SHA256,
    HOLDOUT_CUTOFF_MS,
    MAX_HOLD_MS,
    PRIMARY_SYMBOLS,
    PURGE_ENTRY_MS,
    PURGE_HORIZON_GAP_MS,
    V15_WF_EXPOSED_START_MS,
    WARMUP_START_MS,
    CandidateRuleSpec,
    FeatureAblationSpec,
    FoldSpec,
)

# ---------------------------------------------------------------------------
# Immutable Governance, Protocol, Data & Prior Ledger Pins
# ---------------------------------------------------------------------------

ML02B_TASK_ID: str = "PKG-V15-ML02B-SINGLE-EMPIRICAL-PILOT-20261209"
ML02B_OWNER_AUTH_REF: str = "OWNER-AUTH-V15-ML02B-SINGLE-PILOT-20261209"
ML02B_EVIDENCE_LABEL: str = "EXPOSED_DEV_PURGED_CV"
ML02B_REPLAY_CLASS: str = "BAR_MODELED_REPLAY"
ML02B_PILOT_ID: str = "ML-PILOT-01"
ML02B_MECHANISM_ID: str = "VOL_COMPRESSION_RELEASE_POOL_V1"
ML02B_PRIMARY_ARM_ID: str = "A4_PRIMARY_WITH_PARTIAL_A3B"
ML02B_STAGE: str = "STAGE_2A_DEV_WF"
ML02B_MODEL_TIER: str = "T1_B_PARTIAL_POOL_SLOPES"
ML02B_PRIMARY_EXIT_ID: str = "EXIT_A_FIXED_TB_24H"
ML02B_SECONDARY_DIAG_EXIT_ID: str = "EXIT_B_STAGED_TRAIL_48H"


@dataclass(frozen=True, slots=True)
class ExpectedSlotPolicyIdentity:
    """Exact full-schema selectable_slot_policy identity for ML-PILOT-01 (no wildcard/prefix fallback)."""

    slot: str
    study_id: str
    experiment_id: str
    stage: str
    scope: str
    arm_prefix: str
    max_hold_ms: int
    envelope_id: str
    risk_hold_ms: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "slot": self.slot,
            "study_id": self.study_id,
            "experiment_id": self.experiment_id,
            "stage": self.stage,
            "scope": self.scope,
            "arm_prefix": self.arm_prefix,
            "max_hold_ms": self.max_hold_ms,
            "envelope_id": self.envelope_id,
            "risk_hold_ms": self.risk_hold_ms,
        }


CANONICAL_ML_PILOT01_SLOT_IDENTITY: ExpectedSlotPolicyIdentity = ExpectedSlotPolicyIdentity(
    slot=ML02B_PILOT_ID,
    study_id=ML02B_PILOT_ID,
    experiment_id=ML02B_MECHANISM_ID,
    stage=ML02B_STAGE,
    scope=ML02B_EVIDENCE_LABEL,
    arm_prefix=ML02B_PRIMARY_ARM_ID,
    max_hold_ms=MAX_HOLD_MS,
    envelope_id=ML02B_PRIMARY_EXIT_ID,
    risk_hold_ms=MAX_HOLD_MS,
)

ML02A_BASE_COMMIT: str = "a995ca38fbf5220787020032372b5db964b1b7d3"
EXPECTED_PREREG_FROZEN_SHA256: str = (
    "f79baa8dd69f4b2f8d7d40f93c024e5e1c8898dbbe06263189013de89556e923"
)
EXPECTED_CANDIDATE_MANIFEST_CSV_SHA256: str = (
    "f769dab911a7c494a179acf45b86f683be5c5cfa49d1b63525bb256358bf0fe2"
)
EXPECTED_CANDIDATE_LOGICAL_HASH: str = (
    "e4b119ff0f81b2331a39df5992fa39f5f36d011dea4d9e4e22dd3db92e74d685"
)
EXPECTED_FEATURE_REGISTRY_MANIFEST_SHA256: str = (
    "bebe0e6f5cf4d0c656f8ddef15d94068db5b3967c57170d236f639dda7a144de"
)
EXPECTED_PRIOR_LEDGER_SHA256: str = (
    "d8a436077cad4579ab1bd355ea4aef8d17d2b03932365987f680c357be3732d0"
)
EXPECTED_PRIOR_M_GLOBAL: int = 32
HISTORICAL_M_GLOBAL_BASELINE: int = 19

DEFAULT_PREREG_FROZEN_PATH: Path = Path(
    "/root/workspace/quant/evidence/PKG-V15-ML02A-BLIND-FEASIBILITY-20261209/"
    "pilot_preregistration_v2_frozen_admission.json"
)
DEFAULT_CANDIDATE_MANIFEST_PATH: Path = Path(
    "/root/workspace/quant/evidence/PKG-V15-ML02A-BLIND-FEASIBILITY-20261209/"
    "candidate_event_manifest.csv"
)
DEFAULT_CROSS_BLOCK_DIR: Path = Path(
    "/root/workspace/quant/evidence/PKG-V15-ML02A-CROSS-BLOCK-SENSITIVITY-20261209"
)
DEFAULT_FEATURE_STORE_ROOT: Path = Path("/root/workspace/quant/data/active/hybrid_ml_features/v2")
DEFAULT_DATA03_INVENTORY_PATH: Path = Path(
    "/root/workspace/quant/data/active/hybrid_ml/v1/manifests/inventory_v1.json"
)
DEFAULT_PRIOR_LEDGER_PATH: Path = Path(
    "/root/workspace/quant/evidence/PKG-V15-S02-V2-ATR-FLOOR-TRIAL32-EMPIRICAL-20261208/"
    "trial_ledger_v2_after_trial32.sqlite"
)
DEFAULT_HEAVY_LOCK_PATH: Path = Path("/tmp/quant-wave-d-heavy.lock")

# Frozen after-scan A3b feature admission & missingness flags (from ML-02A freeze)
FROZEN_A3B_ADMITTED: tuple[str, ...] = (
    "global_ls_log_ratio",
    "taker_ls_vol_log_ratio",
)
FROZEN_A3B_EXCLUDED: tuple[str, ...] = (
    "top_trader_ls_log_ratio",
    "top_trader_acct_ls_log_ratio",
)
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

# Non-selectable diagnostic variant count for conservative DSR sensitivity (M_primary + 5)
DIAGNOSTIC_VARIANT_IDS: tuple[str, ...] = (
    "A1_price_only_ablation",
    "A2_plus_vol_flow_ablation",
    "A3a_plus_core_deriv_ablation",
    "companion_estimator_diagnostic",
    "EXIT_B_STAGED_TRAIL_48H_diagnostic",
)
K_DIAGNOSTIC_VARIANTS: int = len(DIAGNOSTIC_VARIANT_IDS)  # 5

# 72h cross-block sensitivity disclosure (retained without retuning 48h protocol)
CROSS_BLOCK_72H_DISCLOSURE: Mapping[str, Any] = {
    "retained_protocol_block_width_hours": 48,
    "sensitivity_72h_guarded_f1_kish": 174.27,
    "t1b_f1_capacity_floor": 160.0,
    "headroom_pct": 8.92,
    "interpretation": (
        "Modest capacity margin under strict 72h cross-cluster guard; eliminates mechanical "
        "fixed-24h cross-cluster overlap but is NOT proof of statistical independence. "
        "Original 48h protocol and T1_B_PARTIAL_POOL_SLOPES retained unaltered."
    ),
}

# Frozen canonical Binance USD-M perpetual tick sizes (matching CANONICAL_INSTRUMENTS)
CANONICAL_TICK_SIZES: Mapping[str, Decimal] = {
    "BTCUSDT": D("0.1"),
    "ETHUSDT": D("0.01"),
    "SOLUSDT": D("0.001"),
}

# Frozen risk & exit constants (EXIT_A_FIXED_TB_24H)
RISK_FLOOR_PCT: Decimal = D("0.0120")  # 120 bps floor
RISK_ATR_MULT: Decimal = D("2.0")
EXIT_A_TAKE_PROFIT_R: Decimal = D("2.0")
EXIT_A_HARD_STOP_R: Decimal = D("-1.0")
EXIT_A_MAX_HOLD_BARS_5M: int = 288  # 24h
EXIT_B_MAX_HOLD_BARS_5M: int = 576  # 48h diagnostic only
EXIT_B_MAX_HOLD_MS: int = 48 * HOUR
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
# Frozen Feature Sets by Ablation Rung
# ---------------------------------------------------------------------------


def frozen_rung_features(rung: str, spec: FeatureAblationSpec | None = None) -> tuple[str, ...]:
    """Return exact frozen feature column list for A1, A2, A3a, or A4_PRIMARY_WITH_PARTIAL_A3B."""
    fspec = spec or FeatureAblationSpec()
    a1 = fspec.a1_price_only
    a2 = a1 + fspec.a2_volume_liquidity
    a3a = a2 + fspec.a3a_core_derivatives
    if rung == "A1":
        return a1
    if rung == "A2":
        return a2
    if rung == "A3a":
        return a3a
    if rung in ("A4", ML02B_PRIMARY_ARM_ID):
        return (
            a3a
            + FROZEN_A3B_ADMITTED
            + fspec.a4_regime_1h
            + fspec.a4_regime_4h_prefixed
            + fspec.a4_regime_1d_prefixed
            + fspec.a4_cross_asset_non_btc
        )
    raise ResearchError(f"Unsupported ablation rung: {rung!r}")


# ---------------------------------------------------------------------------
# Canonical Gate & Validity Contracts (Layer 1 & Layer 2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PilotDecisionThresholds:
    """Exact frozen ML-02B Layer 1 validity invariants and Layer 2 six economic gates."""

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


# ---------------------------------------------------------------------------
# Pre-Outcome Identity Digests (for Trial Ledger V2 & Seal)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PilotIdentityDigests:
    """Immutable SHA-256 digests binding code, frozen protocol, data, partition, spec, exit, scenario, wrapper."""

    admission_sha256: str
    dataset_manifest_sha256: str
    partition_plan_sha256: str
    spec_sha256: str
    wrapper_sha256: str
    exit_sha256: str
    scenario_sha256: str
    code_sha256: str

    def as_dict(self) -> dict[str, str]:
        return {
            "admission_sha256": self.admission_sha256,
            "dataset_manifest_sha256": self.dataset_manifest_sha256,
            "partition_plan_sha256": self.partition_plan_sha256,
            "spec_sha256": self.spec_sha256,
            "wrapper_sha256": self.wrapper_sha256,
            "exit_sha256": self.exit_sha256,
            "scenario_sha256": self.scenario_sha256,
            "code_sha256": self.code_sha256,
        }


def build_pilot_identity_digests(
    *,
    code_commit_sha: str,
    prereg_sha256: str = EXPECTED_PREREG_FROZEN_SHA256,
    candidate_manifest_csv_sha256: str = EXPECTED_CANDIDATE_MANIFEST_CSV_SHA256,
    candidate_logical_hash: str = EXPECTED_CANDIDATE_LOGICAL_HASH,
    feature_store_manifest_sha256: str = EXPECTED_STORE_MANIFEST_SHA256,
    feature_store_content_hash: str = EXPECTED_STORE_CONTENT_HASH,
    feature_registry_manifest_sha256: str = EXPECTED_FEATURE_REGISTRY_MANIFEST_SHA256,
    feature_registry_hash: str = EXPECTED_REGISTRY_HASH,
    source_data03_manifest_sha256: str = EXPECTED_SOURCE_MANIFEST_SHA256,
    owner_auth_ref: str = ML02B_OWNER_AUTH_REF,
    folds: tuple[FoldSpec, ...] = CANONICAL_FOLDS,
) -> PilotIdentityDigests:
    """Compute canonical domain-separated SHA-256 identity digests strictly pre-outcome."""
    if not code_commit_sha or len(code_commit_sha.strip()) < 7:
        raise ResearchError(f"Invalid code_commit_sha: {code_commit_sha!r}")

    code_sha256 = domain_digest(
        "QUANT/V15/ML02B/CODE/V1",
        {"commit_sha": code_commit_sha.strip().lower()},
    )
    dataset_manifest_sha256 = domain_digest(
        "QUANT/V15/ML02B/DATASET_MANIFEST/V1",
        {
            "feature_store_manifest_sha256": feature_store_manifest_sha256,
            "feature_store_content_hash": feature_store_content_hash,
            "feature_registry_manifest_sha256": feature_registry_manifest_sha256,
            "feature_registry_hash": feature_registry_hash,
            "source_data03_manifest_sha256": source_data03_manifest_sha256,
            "holdout_cutoff_ms": HOLDOUT_CUTOFF_MS,
            "primary_symbols": list(PRIMARY_SYMBOLS),
        },
    )
    partition_plan_sha256 = domain_digest(
        "QUANT/V15/ML02B/PARTITION_PLAN/V1",
        {
            "evidence_label": ML02B_EVIDENCE_LABEL,
            "warmup_start_ms": WARMUP_START_MS,
            "cv_start_ms": CV_START_MS,
            "v15_wf_exposed_start_ms": V15_WF_EXPOSED_START_MS,
            "holdout_cutoff_ms": HOLDOUT_CUTOFF_MS,
            "purge_entry_ms": PURGE_ENTRY_MS,
            "purge_horizon_gap_ms": PURGE_HORIZON_GAP_MS,
            "embargo_ms": EMBARGO_MS,
            "folds": [
                {
                    "fold": f.fold,
                    "train_ms": [f.train_start_ms, f.train_end_ms],
                    "val_ms": [f.val_start_ms, f.val_end_ms],
                }
                for f in folds
            ],
        },
    )
    spec_sha256 = domain_digest(
        "QUANT/V15/ML02B/SPEC/V1",
        {
            "pilot_id": ML02B_PILOT_ID,
            "mechanism_id": ML02B_MECHANISM_ID,
            "primary_arm_id": ML02B_PRIMARY_ARM_ID,
            "model_tier": ML02B_MODEL_TIER,
            "candidate_rule_hash": CandidateRuleSpec().rule_hash,
            "candidate_manifest_csv_sha256": candidate_manifest_csv_sha256,
            "candidate_logical_hash": candidate_logical_hash,
            "frozen_a3b_admitted": list(FROZEN_A3B_ADMITTED),
            "frozen_a3b_excluded": list(FROZEN_A3B_EXCLUDED),
            "frozen_admitted_missingness_flags": list(FROZEN_ADMITTED_MISSINGNESS_FLAGS),
            "t1b_max_base_features": T1B_MAX_BASE_FEATURES,
            "t1b_max_interact_features": T1B_MAX_INTERACT_FEATURES,
            "t1b_gamma_str": str(T1B_ASSET_DEVIATION_GAMMA),
            "t1b_eff_dof_budget_str": str(T1B_EFF_DOF_BUDGET),
            "collinearity_prune_str": str(COLLINEARITY_PRUNE_ABS_CORR),
            "min_train_selection_rate_str": str(MIN_TRAIN_SELECTION_RATE),
            "enet_l1_ratio_grid": [str(x) for x in ENET_L1_RATIO_GRID],
            "enet_c_grid": [str(x) for x in ENET_C_GRID],
            "ridge_alpha_grid": [str(x) for x in RIDGE_ALPHA_GRID],
            "switch_minority_class_min_str": str(SWITCH_MINORITY_CLASS_MIN),
        },
    )
    exit_sha256 = domain_digest(
        "QUANT/V15/ML02B/EXIT/V1",
        {
            "primary_exit_id": ML02B_PRIMARY_EXIT_ID,
            "secondary_diag_exit_id": ML02B_SECONDARY_DIAG_EXIT_ID,
            "exec_frame_ms": EXEC_FRAME_MS,
            "max_hold_ms": MAX_HOLD_MS,
            "max_hold_bars_5m": EXIT_A_MAX_HOLD_BARS_5M,
            "risk_floor_pct": str(RISK_FLOOR_PCT),
            "risk_atr_mult": str(RISK_ATR_MULT),
            "hard_stop_r": str(EXIT_A_HARD_STOP_R),
            "take_profit_r": str(EXIT_A_TAKE_PROFIT_R),
            "tie_policy": "STOP_BEFORE_ORDERED_TARGETS",
            "gap_policy": "ADVERSE_OPEN_OR_STOP",
            "terminal_bar_tie": "HARD_STOP_BEFORE_TIME_EXIT",
            "instruments": {
                sym: str(CANONICAL_TICK_SIZES[sym]) for sym in PRIMARY_SYMBOLS
            },
        },
    )
    scenario_sha256 = domain_digest(
        "QUANT/V15/ML02B/SCENARIO/V1",
        {
            "replay_class": ML02B_REPLAY_CLASS,
            "scenarios": [s.as_dict() for s in FROZEN_SCENARIOS],
            "bootstrap_block_days": [14, 21],
            "bootstrap_resamples": 2000,
            "bootstrap_seed": 20261209,
            "k_diagnostic_variants": K_DIAGNOSTIC_VARIANTS,
        },
    )
    wrapper_sha256 = domain_digest(
        "QUANT/V15/ML02B/WRAPPER/V1",
        {
            "module": "quant_research.ml_research.empirical.runner",
            "occupancy_rule": "SINGLE_POSITION_PER_SYMBOL",
            "sizing_mode": "FIXED_INITIAL_RISK_1R",
            "comparators": [
                "C0_UNFILTERED_POOL",
                "C1_SIMPLE_RANK",
                "C2_STRATIFIED_SHUFFLE",
                "C3_FROZEN_B2_SEPARATE_EQUAL_RISK",
            ],
            "rejected_candidate_retention": True,
        },
    )
    admission_sha256 = domain_digest(
        "QUANT/V15/ML02B/ADMISSION/V1",
        {
            "task_id": ML02B_TASK_ID,
            "owner_auth_ref": owner_auth_ref,
            "prereg_sha256": prereg_sha256,
            "dataset_manifest_sha256": dataset_manifest_sha256,
            "partition_plan_sha256": partition_plan_sha256,
            "spec_sha256": spec_sha256,
            "exit_sha256": exit_sha256,
            "scenario_sha256": scenario_sha256,
            "wrapper_sha256": wrapper_sha256,
            "code_sha256": code_sha256,
        },
    )
    return PilotIdentityDigests(
        admission_sha256=admission_sha256,
        dataset_manifest_sha256=dataset_manifest_sha256,
        partition_plan_sha256=partition_plan_sha256,
        spec_sha256=spec_sha256,
        wrapper_sha256=wrapper_sha256,
        exit_sha256=exit_sha256,
        scenario_sha256=scenario_sha256,
        code_sha256=code_sha256,
    )


def canonical_payload_sha256(payload: Mapping[str, Any]) -> str:
    """Deterministic SHA-256 over a JSON-compatible mapping."""
    return digest(jsonable(payload))


__all__ = [
    "AMBIGUOUS_TIE_WARNING_THRESHOLD",
    "CANONICAL_FOLDS",
    "CANONICAL_ML_PILOT01_SLOT_IDENTITY",
    "CANONICAL_TICK_SIZES",
    "COLLINEARITY_PRUNE_ABS_CORR",
    "CROSS_BLOCK_72H_DISCLOSURE",
    "CV_START_MS",
    "DAY",
    "DEFAULT_CANDIDATE_MANIFEST_PATH",
    "DEFAULT_CROSS_BLOCK_DIR",
    "DEFAULT_DATA03_INVENTORY_PATH",
    "DEFAULT_FEATURE_STORE_ROOT",
    "DEFAULT_HEAVY_LOCK_PATH",
    "DEFAULT_PREREG_FROZEN_PATH",
    "DEFAULT_PRIOR_LEDGER_PATH",
    "DIAGNOSTIC_VARIANT_IDS",
    "EMBARGO_MS",
    "ENET_C_GRID",
    "ENET_L1_RATIO_GRID",
    "EXEC_FRAME_MS",
    "EXIT_A_HARD_STOP_R",
    "EXIT_A_MAX_HOLD_BARS_5M",
    "EXIT_A_TAKE_PROFIT_R",
    "EXIT_B_MAX_HOLD_BARS_5M",
    "EXIT_B_MAX_HOLD_MS",
    "EXPECTED_CANDIDATE_LOGICAL_HASH",
    "EXPECTED_CANDIDATE_MANIFEST_CSV_SHA256",
    "EXPECTED_FEATURE_REGISTRY_MANIFEST_SHA256",
    "EXPECTED_PREREG_FROZEN_SHA256",
    "EXPECTED_PRIOR_LEDGER_SHA256",
    "EXPECTED_PRIOR_M_GLOBAL",
    "EXPECTED_REGISTRY_HASH",
    "EXPECTED_SOURCE_MANIFEST_SHA256",
    "EXPECTED_STORE_CONTENT_HASH",
    "EXPECTED_STORE_MANIFEST_SHA256",
    "FROZEN_A3B_ADMITTED",
    "FROZEN_A3B_EXCLUDED",
    "FROZEN_ADMITTED_MISSINGNESS_FLAGS",
    "FROZEN_SCENARIOS",
    "HISTORICAL_M_GLOBAL_BASELINE",
    "HOLDOUT_CUTOFF_MS",
    "HOUR",
    "K_DIAGNOSTIC_VARIANTS",
    "MAX_HOLD_MS",
    "MINUTE",
    "MIN_TRAIN_SELECTION_RATE",
    "ML02A_BASE_COMMIT",
    "ML02B_EVIDENCE_LABEL",
    "ML02B_MECHANISM_ID",
    "ML02B_MODEL_TIER",
    "ML02B_OWNER_AUTH_REF",
    "ML02B_PILOT_ID",
    "ML02B_PRIMARY_ARM_ID",
    "ML02B_PRIMARY_EXIT_ID",
    "ML02B_REPLAY_CLASS",
    "ML02B_SECONDARY_DIAG_EXIT_ID",
    "ML02B_STAGE",
    "ML02B_TASK_ID",
    "MTM_CONSERVATION_TOL",
    "PRIMARY_SYMBOLS",
    "PURGE_ENTRY_MS",
    "PURGE_HORIZON_GAP_MS",
    "RIDGE_ALPHA_GRID",
    "RISK_ATR_MULT",
    "RISK_FLOOR_PCT",
    "SCENARIO_BY_ID",
    "SWITCH_MINORITY_CLASS_MIN",
    "T1B_ASSET_DEVIATION_GAMMA",
    "T1B_EFF_DOF_BUDGET",
    "T1B_MAX_BASE_FEATURES",
    "T1B_MAX_INTERACT_FEATURES",
    "T1B_MAX_MISSINGNESS_FLAGS",
    "T1B_MAX_NOMINAL_PARAMS",
    "V15_WF_EXPOSED_START_MS",
    "WARMUP_START_MS",
    "ExecutionScenarioSpec",
    "ExpectedSlotPolicyIdentity",
    "PilotDecisionThresholds",
    "PilotIdentityDigests",
    "build_pilot_identity_digests",
    "canonical_payload_sha256",
    "frozen_rung_features",
]
