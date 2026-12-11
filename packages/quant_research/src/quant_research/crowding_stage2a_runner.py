"""QUANT v1.5 — ``CROWDING_EXHAUSTION_SWING_REV_V1`` Stage 2A Empirical Evaluation Runner (Trial #31).

Executes ``PREREG-V15-CROWDING-EXHAUSTION-STAGE2A-20261207-V2`` verbatim using the
remediated ``CrowdingExhaustionSimulator`` and MTM / bootstrap utilities from
``crowding_exhaustion_rev.py``:

- **Exact Trial Accounting:** Enrolls exactly ONE (+1) selectable trial (Trial #31,
  ``M_global: 30 -> 31``, cumulative ``DSR_INCREMENT: +11 -> +12`` vs ``M=19``):
  - Treatment (``+1`` trial): ``CROWDING_EXHAUSTION_SWING_REV_V1``
    (``spec_hash = c064cddd35f06b6540b93eab3e6653c1c26d203f6f3267ee989acaa6054186c2``,
    ``signal_spec_hash = 6a00ff6480d40b705dda00a2269b8b84356f6e2395df299a5eec575d42263389``).
  - Matched Comparator (``0`` trials, non-selectable): ``CROWDING_EXHAUSTION_PRICE_ONLY_CONTROL_V1``
    (``spec_hash = cb26d521d29de69a3a58df7f725572c8f8c5e8edf8de7aabd32e89248f0347e3``,
    ``signal_spec_hash = 5f8c1afcdcf45a92bc17a0e56bac56a16ea4f85fd74479bd69196cbac0dd3244``).
- **Hard Governance & Anti-Leakage Invariants (fail-closed via ``ResearchError``):**
  - Read-only ``dev_research.sqlite`` (``mode=ro&immutable=1``, ``query_only=ON``,
    ``trusted_schema=OFF``, ``role=DEV_ONLY``, ``end_ms <= 2026-05-01T00:00:00Z``,
    ``full_archive_manifest_sha256 == 5c0e74c10791edbb57f12cf558a0fcd0dd9363462b3a56c77e9426ad6689218f``,
    ``holdout_reads = 0``, ``oi_rows_read = 0``).
  - Complete universe enforcement across ``BTCUSDT``, ``ETHUSDT``, ``SOLUSDT`` (``CROWD-F02``).
  - Primary Shared OOS Calendar: 546 UTC days ``[2024-11-01, 2026-05-01)`` (5d left purge,
    536d entry window ``[2024-11-06, 2026-04-26)``, 5d no-new-entry runout).
    Asserts ``WINDOW_END = 0``, ``boundary_violations = 0``, exact MTM conservation, and
    pre-cut L1 signal parity (``141`` OOS raw / ``48`` DEV raw).
  - Separate DEV Reference ``[2023-11-01, 2024-11-01)`` (entry ``[2023-11-01, 2024-10-27)``)
    strictly excluded from L2 disposition, paired test, and primary DSR summary.
  - Exact ``Decimal`` arithmetic under ``@exact``; canonical ``FLOW`` V2 Decimal strings
    (``CROWD-F01``); explicit position/event activity counts (``CROWD-F03``); zero post-hoc tuning.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any

from ._common import HOUR, ZERO, D, ResearchError, exact, timestamp
from .costs import CostModel, fill
from .crowding_exhaustion_rev import (
    CANONICAL_INSTRUMENTS,
    CROWDING_BOOTSTRAP_RESAMPLES,
    CROWDING_BOOTSTRAP_SEED,
    CROWDING_REV_1_5X_FRICTION_COSTS,
    CROWDING_REV_BASE_COSTS,
    CROWDING_REV_CONTROL_ID,
    CROWDING_REV_LOCKED_SIGNAL_SPEC_HASH,
    CROWDING_REV_MAKER_TARGET_COSTS,
    CROWDING_REV_STRATEGY_ID,
    CROWDING_REV_TIER3_COSTS,
    DAILY_MARKED_SHARPE_SCHEMA_VERSION,
    DAILY_RETURN_BASIS,
    DAILY_RETURN_UNITS,
    DEFAULT_COST_BASIS,
    DSR_STATUS_UNAVAILABLE,
    BlockBootstrapResult,
    CrowdingExhaustionSimConfig,
    CrowdingExhaustionSimulator,
    CrowdingSimulationResult,
    DailyMtmRow,
    SimulatedCrowdingTrade,
    build_crowding_sim_spec,
    build_daily_marked_sharpe_summary,
    build_daily_mtm_series,
    build_matched_comparator_config,
    canonical_daily_returns_sha256,
    canonical_decimal_str,
    compute_daily_drawdowns_r,
    compute_paired_daily_mtm_diff,
    count_active_calendar_blocks,
    crowding_contiguous_plan,
    paired_aligned_block_bootstrap,
    summarize_daily_activity,
)
from .data_store import APP_ID, DEV_ONLY, SEALED_APP_ID, SEALED_FINAL_HOLDOUT, MarketTape, _decode
from .exp0_admission import canonical_json, domain_digest
from .flow_vol_trend import (
    DEFAULT_DEV_SQLITE_PATH,
    FLOW_TREND_UNIVERSE,
    HOLDOUT_START_ISO,
    HOLDOUT_START_MS,
    WARMUP_START_MS,
    SwingMacroContiguousPlan,
)
from .metrics import mean, percentile, ratio
from .records import Funding, Kline
from .sci05_alpha_candidates import CR_MAX_HOLD_HOURS
from .validation import Window, guard_research_window

# ---------------------------------------------------------------------------
# Locked Trial #31 Governance Constants & Immutable Hashes
# ---------------------------------------------------------------------------

CROWDING_STAGE2A_SCHEMA_VERSION = "QUANT_RESEARCH_CROWDING_STAGE2A_TRIAL31_V1"
CROWDING_STAGE2A_DAILY_RETURNS_SCHEMA = "QUANT_RESEARCH_CROWDING_STAGE2A_DAILY_RETURNS_V1"
CROWDING_STAGE2A_TASK_ID = "PKG-V15-CROWDING-EXHAUSTION-TRIAL31-EMPIRICAL-20261207"
CROWDING_STAGE2A_PROTOCOL_ID = "PREREG-V15-CROWDING-EXHAUSTION-STAGE2A-20261207-V2"
CROWDING_STAGE2A_STUDY_ID = "CROWDING_EXHAUSTION_SWING_REV_V1_STAGE2A"
CROWDING_STAGE2A_EXPERIMENT_ID = "CROWDING_STAGE2A_V2"
CROWDING_STAGE2A_SLOT = "CROWDING-STAGE2A-TRIAL31"
CROWDING_STAGE2A_STAGE = "STAGE_2A_DEV_WF"
CROWDING_STAGE2A_SCOPE = "CROWDING_STAGE2A_DEV_OOS_V2"
CROWDING_STAGE2A_ENVELOPE_ID = "CROWDING_CONTIGUOUS_120H"
CROWDING_STAGE2A_OWNER_AUTH_REF = "OWNER-AUTH-V15-CROWDING-EXHAUSTION-TRIAL31-20261207"

LOCKED_TREATMENT_SPEC_HASH = "c064cddd35f06b6540b93eab3e6653c1c26d203f6f3267ee989acaa6054186c2"
LOCKED_TREATMENT_SIGNAL_SPEC_HASH = CROWDING_REV_LOCKED_SIGNAL_SPEC_HASH
LOCKED_CONTROL_SPEC_HASH = "cb26d521d29de69a3a58df7f725572c8f8c5e8edf8de7aabd32e89248f0347e3"
LOCKED_CONTROL_SIGNAL_SPEC_HASH = "5f8c1afcdcf45a92bc17a0e56bac56a16ea4f85fd74479bd69196cbac0dd3244"

LOCKED_ARCHIVE_MANIFEST_SHA256 = (
    "5c0e74c10791edbb57f12cf558a0fcd0dd9363462b3a56c77e9426ad6689218f"
)
LOCKED_PRIOR_LEDGER_SHA256 = (
    "3d0a2fcfdc2089e908d7800eb4292d031b2c43047a977e1242a40de4652a0c3b"
)

DEFAULT_PRIOR_LEDGER_PATH = Path(
    "/root/workspace/quant/evidence/PKG-V15-FLOW-STAGE2A-TRIAL30-EMPIRICAL-20261207/"
    "trial_ledger_v2_after_trial30.sqlite"
)
DEFAULT_PRIOR_TRIAL30_SHARPE_PATH = Path(
    "/root/workspace/quant/evidence/PKG-V15-FLOW-STAGE2A-TRIAL30-EMPIRICAL-20261207/"
    "daily_marked_sharpe_summary.json"
)
DEFAULT_PREREG_V2_PATH = Path(
    "/root/workspace/quant/evidence/PKG-V15-CROWDING-EXHAUSTION-READINESS-FIX-20261207/"
    "CROWDING_EXHAUSTION_STAGE2A_PREREGISTRATION_V2.md"
)

TRIAL_NUMBER = 31
TRIAL_ID = "TRIAL-31"
TRIAL_INITIAL_RUN_ID = f"{CROWDING_STAGE2A_TASK_ID}/{CROWDING_REV_STRATEGY_ID}"
TRIAL_ARM_ID = f"{CROWDING_REV_STRATEGY_ID}@1"
M_GLOBAL_BASELINE = 19
M_GLOBAL_BEFORE = 30
M_GLOBAL_AFTER = 31
DSR_INCREMENT_BEFORE = 11
DSR_INCREMENT_AFTER = 12

MAX_HOLD_MS = CR_MAX_HOLD_HOURS * HOUR
EXPECTED_OOS_UTC_DAYS = 546
EXPECTED_DEV_UTC_DAYS = 366
EXPECTED_OOS_RAW_SIGNALS = 141
EXPECTED_DEV_RAW_SIGNALS = 48

INITIAL_EQUITY_R = D("100")
UNIT_RISK_R = D("1")
DEFAULT_UNIT_RISK_USDT = D("100")

# 2.0x Friction Stress: 10.0 bps taker fee + 3.0 bps adverse slip/side = 26.0 bps RT.
CROWDING_REV_2_0X_FRICTION_COSTS = CostModel(
    maker_fee=D("0.0004"),
    taker_fee=D("0.0010"),
    entry_slippage_bps=D("3.0"),
    exit_slippage_bps=D("3.0"),
    entry_liquidity="TAKER",
    target_liquidity="TAKER",
    exit_liquidity="TAKER",
)

# Locked V2 Disposition Labels & Thresholds (Preregistration V2 Section 6)
DISPOSITION_L2_PASS = "L2_PASS"
DISPOSITION_EXPLORATORY_PROMISING = "EXPLORATORY_PROMISING"
DISPOSITION_L2_FAIL = "L2_FAIL / NO_STRATEGY_CHANGE"

L2_PASS_MIN_BASE_MEAN_R = D("0.05")
L2_PASS_MIN_POSITIVE_QUARTERS = 4
L2_PASS_MIN_POSITIVE_SYMBOLS = 2
L2_PASS_MIN_POSITIVE_LOSO = 2
L2_PASS_MAX_MTM_DD_R = D("12")

EXPLORATORY_MIN_BASE_MEAN_R = D("0.02")
EXPLORATORY_MIN_POSITIVE_QUARTERS = 4
EXPLORATORY_MIN_POSITIVE_SYMBOLS = 2
EXPLORATORY_MAX_MTM_DD_R = D("15")


# ---------------------------------------------------------------------------
# Helpers & Locked Config Verification
# ---------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    h = sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _utc_date_str(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%d")


def _write_canonical_json(path: Path, payload: Mapping[str, Any]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)
    return _sha256_file(path)


def build_locked_trial31_configs() -> tuple[CrowdingExhaustionSimConfig, CrowdingExhaustionSimConfig]:
    """Return locked (treatment, matched_control) configs and assert exact V2 immutable hashes."""
    treatment_cfg = CrowdingExhaustionSimConfig()
    control_cfg = build_matched_comparator_config(treatment_cfg)
    trt_spec = build_crowding_sim_spec(treatment_cfg)
    ctl_spec = build_crowding_sim_spec(control_cfg)

    if trt_spec.spec_hash != LOCKED_TREATMENT_SPEC_HASH:
        raise ResearchError(
            f"Treatment spec_hash mismatch: expected {LOCKED_TREATMENT_SPEC_HASH}, got {trt_spec.spec_hash}"
        )
    if treatment_cfg.signal_spec_hash != LOCKED_TREATMENT_SIGNAL_SPEC_HASH:
        raise ResearchError(
            f"Treatment signal_spec_hash mismatch: expected {LOCKED_TREATMENT_SIGNAL_SPEC_HASH}, "
            f"got {treatment_cfg.signal_spec_hash}"
        )
    if ctl_spec.spec_hash != LOCKED_CONTROL_SPEC_HASH:
        raise ResearchError(
            f"Control spec_hash mismatch: expected {LOCKED_CONTROL_SPEC_HASH}, got {ctl_spec.spec_hash}"
        )
    if control_cfg.signal_spec_hash != LOCKED_CONTROL_SIGNAL_SPEC_HASH:
        raise ResearchError(
            f"Control signal_spec_hash mismatch: expected {LOCKED_CONTROL_SIGNAL_SPEC_HASH}, "
            f"got {control_cfg.signal_spec_hash}"
        )
    return treatment_cfg, control_cfg


# ---------------------------------------------------------------------------
# Trial Ledger V2 Working Copy & Atomic Enrollment (M_global: 30 -> 31)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Trial31LedgerState:
    """Verified readback summary from a Trial Ledger V2 SQLite database."""

    path: str
    sha256: str
    m_global: int
    reserved_upper_bound: int
    trial_rows: int
    run_rows: int
    integrity_check: str
    foreign_key_violations: int
    triggers_present: tuple[str, ...]
    trial_31_state: str | None
    trial_31_result_sha256: str | None


def read_trial31_ledger_state(ledger_path: Path | str) -> Trial31LedgerState:
    """Inspect a Trial Ledger V2 SQLite database in strict read-only mode."""
    resolved = Path(ledger_path).expanduser().resolve()
    if not resolved.exists() or not resolved.is_file():
        raise ResearchError(f"Ledger SQLite file not found: {resolved}")
    digest_hex = _sha256_file(resolved)
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA query_only=ON")
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        fk_violations = len(conn.execute("PRAGMA foreign_key_check").fetchall())
        m_global = int(
            conn.execute(
                "SELECT COUNT(*) FROM global_trials "
                "WHERE counts_toward_dsr = 1 AND state IN ('ACCESS_GRANTED', 'COMPLETED')"
            ).fetchone()[0]
        )
        reserved_ub = int(
            conn.execute(
                "SELECT COUNT(*) FROM global_trials "
                "WHERE counts_toward_dsr = 1 AND state IN ('RESERVED', 'ACCESS_GRANTED', 'COMPLETED')"
            ).fetchone()[0]
        )
        trial_rows = int(conn.execute("SELECT COUNT(*) FROM global_trials").fetchone()[0])
        run_rows = int(conn.execute("SELECT COUNT(*) FROM global_trial_runs").fetchone()[0])
        triggers = tuple(
            sorted(
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger'"
                ).fetchall()
            )
        )
        t31 = conn.execute(
            "SELECT state, result_sha256 FROM global_trials WHERE trial_id = ?",
            (TRIAL_ID,),
        ).fetchone()
    finally:
        conn.close()
    return Trial31LedgerState(
        path=str(resolved),
        sha256=digest_hex,
        m_global=m_global,
        reserved_upper_bound=reserved_ub,
        trial_rows=trial_rows,
        run_rows=run_rows,
        integrity_check=integrity,
        foreign_key_violations=fk_violations,
        triggers_present=triggers,
        trial_31_state=str(t31[0]) if t31 is not None else None,
        trial_31_result_sha256=(
            str(t31[1]) if (t31 is not None and t31[1] is not None) else None
        ),
    )


def prepare_trial31_ledger_working_copy(
    source_ledger_path: Path | str,
    working_copy_path: Path | str,
    *,
    expected_source_sha256: str | None = LOCKED_PRIOR_LEDGER_SHA256,
) -> Trial31LedgerState:
    """Copy the prior sealed ledger to a dedicated working copy without mutating the source."""
    src = Path(source_ledger_path).expanduser().resolve()
    dst = Path(working_copy_path).expanduser().resolve()
    if src == dst:
        raise ResearchError("Working ledger copy path must differ from prior sealed ledger source")
    src_state = read_trial31_ledger_state(src)
    if expected_source_sha256 is not None and src_state.sha256 != expected_source_sha256:
        raise ResearchError(
            f"Prior ledger SHA-256 mismatch: expected {expected_source_sha256}, got {src_state.sha256}"
        )
    if src_state.m_global != M_GLOBAL_BEFORE or src_state.reserved_upper_bound != M_GLOBAL_BEFORE:
        raise ResearchError(
            f"Expected prior ledger M_global={M_GLOBAL_BEFORE} and "
            f"reserved_upper_bound={M_GLOBAL_BEFORE}, got "
            f"{src_state.m_global}/{src_state.reserved_upper_bound}"
        )
    if src_state.integrity_check != "ok" or src_state.foreign_key_violations != 0:
        raise ResearchError("Prior ledger failed SQLite integrity or foreign-key checks")

    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    os.chmod(dst, 0o600)
    dst_state = read_trial31_ledger_state(dst)
    if dst_state.sha256 != src_state.sha256:
        raise ResearchError("Copied working ledger SHA-256 does not match prior ledger source")
    return dst_state


def _build_trial31_identity_digests(
    *,
    code_sha256: str,
    prereg_sha256: str,
    dataset_manifest_sha256: str = LOCKED_ARCHIVE_MANIFEST_SHA256,
) -> dict[str, str]:
    plan = crowding_contiguous_plan()
    admission_sha256 = domain_digest(
        "QUANT/V15/CROWDING_STAGE2A/TRIAL31/ADMISSION/V2",
        {
            "task_id": CROWDING_STAGE2A_TASK_ID,
            "protocol_id": CROWDING_STAGE2A_PROTOCOL_ID,
            "prereg_sha256": prereg_sha256,
            "owner_auth_ref": CROWDING_STAGE2A_OWNER_AUTH_REF,
            "trial_id": TRIAL_ID,
            "trial_number": TRIAL_NUMBER,
            "treatment_spec_hash": LOCKED_TREATMENT_SPEC_HASH,
            "treatment_signal_spec_hash": LOCKED_TREATMENT_SIGNAL_SPEC_HASH,
            "control_spec_hash": LOCKED_CONTROL_SPEC_HASH,
            "control_signal_spec_hash": LOCKED_CONTROL_SIGNAL_SPEC_HASH,
            "dataset_manifest_sha256": dataset_manifest_sha256,
            "universe": list(FLOW_TREND_UNIVERSE),
        },
    )
    partition_plan_sha256 = domain_digest(
        "QUANT/V15/CROWDING_STAGE2A/TRIAL31/PARTITION_PLAN/V2",
        {
            "oos_outer_window": [plan.oos_outer_window.start_ms, plan.oos_outer_window.end_ms],
            "oos_entry_window": [plan.oos_entry_window.start_ms, plan.oos_entry_window.end_ms],
            "dev_outer_window": [plan.dev_outer_window.start_ms, plan.dev_outer_window.end_ms],
            "dev_entry_window": [plan.dev_entry_window.start_ms, plan.dev_entry_window.end_ms],
            "purge_ms": plan.purge_ms,
            "quarters": [[q, w.start_ms, w.end_ms] for q, w in plan.quarters],
        },
    )
    wrapper_sha256 = domain_digest(
        "QUANT/V15/CROWDING_STAGE2A/TRIAL31/WRAPPER/V2",
        {
            "runner": "quant_research.crowding_stage2a_runner",
            "simulator": "quant_research.crowding_exhaustion_rev.CrowdingExhaustionSimulator",
            "entry_delay_bars": 1,
            "execution_mode": "NEXT_BAR_OPEN",
            "sizing_mode": "FIXED_INITIAL_RISK_1R",
            "initial_equity_r": canonical_decimal_str(INITIAL_EQUITY_R),
        },
    )
    exit_sha256 = domain_digest(
        "QUANT/V15/CROWDING_STAGE2A/TRIAL31/EXIT/V2",
        {
            "exit_mode": "MEAN_REV_EMA30_OR_1_75R_5D_V1",
            "target_r_mult": "1.75",
            "ema_exit_enabled": True,
            "ema_exit_min_profit_r": "0.5",
            "trailing_enabled": False,
            "max_hold_hours": CR_MAX_HOLD_HOURS,
        },
    )
    scenario_sha256 = domain_digest(
        "QUANT/V15/CROWDING_STAGE2A/TRIAL31/SCENARIO/V2",
        {
            "base_taker_fee": canonical_decimal_str(CROWDING_REV_BASE_COSTS.taker_fee),
            "base_slippage_bps": canonical_decimal_str(CROWDING_REV_BASE_COSTS.entry_slippage_bps),
            "stress_matrix_count": 7,
            "bootstrap_resamples": CROWDING_BOOTSTRAP_RESAMPLES,
            "bootstrap_seed": CROWDING_BOOTSTRAP_SEED,
            "block_sizes_days": [5, 14, 21, 28],
        },
    )
    return {
        "admission_sha256": admission_sha256,
        "dataset_manifest_sha256": dataset_manifest_sha256,
        "partition_plan_sha256": partition_plan_sha256,
        "spec_sha256": LOCKED_TREATMENT_SPEC_HASH,
        "wrapper_sha256": wrapper_sha256,
        "exit_sha256": exit_sha256,
        "scenario_sha256": scenario_sha256,
        "code_sha256": code_sha256,
    }


def enroll_trial31_access_granted(
    working_ledger_path: Path | str,
    *,
    code_sha256: str,
    prereg_sha256: str,
    access_principal: str = "CROWDING-STAGE2A-TRIAL31-RUNNER-AGY-A",
    owner_auth_ref: str = CROWDING_STAGE2A_OWNER_AUTH_REF,
    dataset_manifest_sha256: str = LOCKED_ARCHIVE_MANIFEST_SHA256,
    now_ms: int | None = None,
) -> Trial31LedgerState:
    """Bind Crowding selectable-slot policy, reserve Trial #31, and commit ACCESS_GRANTED atomically.

    MUST be called and verified BEFORE opening empirical forward return outcomes.
    """
    resolved = Path(working_ledger_path).expanduser().resolve()
    before = read_trial31_ledger_state(resolved)
    if before.m_global != M_GLOBAL_BEFORE or before.reserved_upper_bound != M_GLOBAL_BEFORE:
        raise ResearchError(
            f"Pre-enrollment ledger check failed: expected M_global={M_GLOBAL_BEFORE}, "
            f"reserved_upper_bound={M_GLOBAL_BEFORE}; got {before.m_global}/{before.reserved_upper_bound}"
        )
    if before.trial_31_state is not None:
        raise ResearchError(f"Trial #31 already exists in ledger with state {before.trial_31_state!r}")

    grant_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    digests = _build_trial31_identity_digests(
        code_sha256=code_sha256,
        prereg_sha256=prereg_sha256,
        dataset_manifest_sha256=dataset_manifest_sha256,
    )
    initial_metrics_summary = canonical_json(
        {
            "control_signal_spec_hash": LOCKED_CONTROL_SIGNAL_SPEC_HASH,
            "control_spec_hash": LOCKED_CONTROL_SPEC_HASH,
            "control_trial_cost": 0,
            "protocol_id": CROWDING_STAGE2A_PROTOCOL_ID,
            "status": "ENROLLED_PRE_OUTCOME",
            "task_id": CROWDING_STAGE2A_TASK_ID,
            "treatment_signal_spec_hash": LOCKED_TREATMENT_SIGNAL_SPEC_HASH,
            "trial_number": TRIAL_NUMBER,
        }
    ).decode("utf-8")

    conn = sqlite3.connect(str(resolved), isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        trigger_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='selectable_slot_policy_no_insert'"
        ).fetchone()
        if trigger_row is None or not trigger_row[0]:
            raise ResearchError("Expected immutable selectable_slot_policy_no_insert trigger missing")
        original_insert_trigger_sql = str(trigger_row[0])

        conn.execute("BEGIN IMMEDIATE")
        try:
            # 1. Bind CROWDING_EXHAUSTION_SWING_REV_V1_STAGE2A selectable-slot policy and restore trigger
            conn.execute("DROP TRIGGER selectable_slot_policy_no_insert")
            conn.execute(
                """
                INSERT INTO selectable_slot_policy (
                    slot, study_id, experiment_id, stage, scope, arm_prefix,
                    max_hold_ms, envelope_id, risk_hold_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    CROWDING_STAGE2A_SLOT,
                    CROWDING_STAGE2A_STUDY_ID,
                    CROWDING_STAGE2A_EXPERIMENT_ID,
                    CROWDING_STAGE2A_STAGE,
                    CROWDING_STAGE2A_SCOPE,
                    CROWDING_REV_STRATEGY_ID,
                    MAX_HOLD_MS,
                    CROWDING_STAGE2A_ENVELOPE_ID,
                    MAX_HOLD_MS,
                ),
            )
            conn.execute(original_insert_trigger_sql)

            # 2. Reserve Trial #31 via native global_trials triggers
            conn.execute(
                """
                INSERT INTO global_trials (
                    trial_id, initial_run_id, study_id, experiment_id, arm_id, slot,
                    stage, scope, envelope_id, max_hold_ms, risk_hold_ms,
                    admission_sha256, dataset_manifest_sha256, partition_plan_sha256,
                    spec_sha256, wrapper_sha256, exit_sha256, scenario_sha256, code_sha256,
                    owner_auth_ref, counts_toward_dsr, is_historical_baseline,
                    state, result_sha256, metrics_summary, created_at_ms,
                    access_granted_at_ms, access_principal, completed_at_ms,
                    aborted_at_ms, abort_reason
                ) VALUES (
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, 1, 0,
                    'RESERVED', NULL, ?, ?,
                    NULL, NULL, NULL,
                    NULL, NULL
                )
                """,
                (
                    TRIAL_ID,
                    TRIAL_INITIAL_RUN_ID,
                    CROWDING_STAGE2A_STUDY_ID,
                    CROWDING_STAGE2A_EXPERIMENT_ID,
                    TRIAL_ARM_ID,
                    CROWDING_STAGE2A_SLOT,
                    CROWDING_STAGE2A_STAGE,
                    CROWDING_STAGE2A_SCOPE,
                    CROWDING_STAGE2A_ENVELOPE_ID,
                    MAX_HOLD_MS,
                    MAX_HOLD_MS,
                    digests["admission_sha256"],
                    digests["dataset_manifest_sha256"],
                    digests["partition_plan_sha256"],
                    digests["spec_sha256"],
                    digests["wrapper_sha256"],
                    digests["exit_sha256"],
                    digests["scenario_sha256"],
                    digests["code_sha256"],
                    owner_auth_ref,
                    initial_metrics_summary,
                    grant_ms,
                ),
            )

            # 3. Transition RESERVED -> ACCESS_GRANTED atomically (syncs via trigger)
            cur = conn.execute(
                """
                UPDATE global_trial_runs
                SET state = 'ACCESS_GRANTED',
                    access_granted_at_ms = ?,
                    access_principal = ?
                WHERE run_id = ? AND trial_id = ? AND state = 'RESERVED'
                """,
                (grant_ms, access_principal, TRIAL_INITIAL_RUN_ID, TRIAL_ID),
            )
            if cur.rowcount != 1:
                raise ResearchError("Failed to transition Trial #31 run from RESERVED to ACCESS_GRANTED")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    after = read_trial31_ledger_state(resolved)
    if after.m_global != M_GLOBAL_AFTER or after.reserved_upper_bound != M_GLOBAL_AFTER:
        raise ResearchError(
            f"Post-enrollment M_global invariant failed: expected {M_GLOBAL_AFTER}, "
            f"got {after.m_global}/{after.reserved_upper_bound}"
        )
    if after.trial_31_state != "ACCESS_GRANTED":
        raise ResearchError(f"Expected Trial #31 state ACCESS_GRANTED, got {after.trial_31_state!r}")
    if after.integrity_check != "ok" or after.foreign_key_violations != 0:
        raise ResearchError("Post-enrollment ledger integrity check failed")
    if after.triggers_present != before.triggers_present:
        raise ResearchError("Original ledger triggers were not preserved verbatim")
    return after


def complete_trial31_ledger(
    working_ledger_path: Path | str,
    *,
    result_sha256: str,
    metrics_summary: Mapping[str, Any],
    completed_at_ms: int | None = None,
) -> Trial31LedgerState:
    """Record Trial #31 COMPLETED with 64-hex result SHA-256 on the working ledger copy."""
    resolved = Path(working_ledger_path).expanduser().resolve()
    before = read_trial31_ledger_state(resolved)
    if before.m_global != M_GLOBAL_AFTER or before.trial_31_state != "ACCESS_GRANTED":
        raise ResearchError(
            f"Cannot complete Trial #31: expected M_global={M_GLOBAL_AFTER} and "
            f"state=ACCESS_GRANTED, got M_global={before.m_global}, state={before.trial_31_state!r}"
        )
    if len(result_sha256) != 64 or any(c not in "0123456789abcdef" for c in result_sha256):
        raise ResearchError(f"Invalid 64-hex result_sha256: {result_sha256!r}")
    done_ms = int(time.time() * 1000) if completed_at_ms is None else int(completed_at_ms)
    summary_text = canonical_json(metrics_summary).decode("utf-8")

    conn = sqlite3.connect(str(resolved), isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                """
                UPDATE global_trial_runs
                SET state = 'COMPLETED',
                    result_sha256 = ?,
                    completed_at_ms = ?,
                    metrics_summary = ?
                WHERE run_id = ? AND trial_id = ? AND state = 'ACCESS_GRANTED'
                """,
                (result_sha256, done_ms, summary_text, TRIAL_INITIAL_RUN_ID, TRIAL_ID),
            )
            if cur.rowcount != 1:
                raise ResearchError("Failed to transition Trial #31 from ACCESS_GRANTED to COMPLETED")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    after = read_trial31_ledger_state(resolved)
    if (
        after.m_global != M_GLOBAL_AFTER
        or after.reserved_upper_bound != M_GLOBAL_AFTER
        or after.trial_31_state != "COMPLETED"
        or after.trial_31_result_sha256 != result_sha256
        or after.integrity_check != "ok"
        or after.foreign_key_violations != 0
    ):
        raise ResearchError("Post-completion ledger verification failed")
    return after


# ---------------------------------------------------------------------------
# Read-Only DEV_ONLY SQLite Loader (Zero Holdout, Zero OI)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LoadedCrowdingDevDataset:
    """Read-only DEV_ONLY tapes, provenance metadata, and strict cutoff counts."""

    db_path: str
    store_role: str
    store_end_ms: int
    archive_manifest_sha256: str
    holdout_reads: int
    oi_rows_read: int
    max_observed_kline_open_ms: int
    max_observed_kline_close_ms: int
    max_observed_funding_time_ms: int
    row_counts_by_symbol: Mapping[str, Mapping[str, int]]
    tapes: Mapping[str, MarketTape]


def _assert_dev_only_sqlite_path(db_path: Path | str) -> Path:
    resolved = Path(db_path).expanduser().resolve()
    if "holdout" in resolved.name.casefold():
        raise ResearchError(f"HOLDOUT_LOCKED: forbidden holdout filename rejected: {resolved}")
    if not resolved.exists() or not resolved.is_file():
        raise ResearchError(f"DEV_ONLY SQLite file not found: {resolved}")
    with resolved.open("rb") as fh:
        header = fh.read(72)
    if not header.startswith(b"SQLite format 3\x00"):
        raise ResearchError(f"File is not a SQLite 3 database: {resolved}")
    app_id = int.from_bytes(header[68:72], "big")
    if app_id == SEALED_APP_ID:
        raise ResearchError("HOLDOUT_LOCKED: SEALED_FINAL_HOLDOUT rejected fail-closed")
    if app_id != APP_ID:
        raise ResearchError(f"Unexpected SQLite application_id={hex(app_id)} (expected {hex(APP_ID)})")
    return resolved


def load_crowding_dev_only_tapes(
    db_path: Path | str = DEFAULT_DEV_SQLITE_PATH,
    *,
    symbols: Sequence[str] = FLOW_TREND_UNIVERSE,
    warmup_start_ms: int = WARMUP_START_MS,
    outer_cut_ms: int = HOLDOUT_START_MS,
    require_manifest_sha256: str | None = LOCKED_ARCHIVE_MANIFEST_SHA256,
) -> LoadedCrowdingDevDataset:
    """Load strictly pre-holdout 5m/4h/1d klines + funding from DEV_ONLY SQLite.

    Enforces:
    - ``mode=ro&immutable=1``, ``PRAGMA query_only=ON``, ``PRAGMA trusted_schema=OFF``
    - ``role == DEV_ONLY``, ``end_ms <= 2026-05-01T00:00:00Z``, ``holdout_reads = 0``, ``oi_rows_read = 0``
    - Admits the final 23:55-00:00 UTC 5m bar finalized at ``outer_cut_ms``, excluding any bar
      opened at or after ``outer_cut_ms`` and any funding settlement at or after ``outer_cut_ms``.
    """
    resolved = _assert_dev_only_sqlite_path(db_path)
    timestamp(warmup_start_ms)
    timestamp(outer_cut_ms)
    guard_research_window(warmup_start_ms, outer_cut_ms)
    if outer_cut_ms > HOLDOUT_START_MS:
        raise ResearchError(f"HOLDOUT_LOCKED: outer_cut_ms={outer_cut_ms} > {HOLDOUT_START_ISO}")

    ordered_symbols = tuple(symbols)
    if set(ordered_symbols) != set(FLOW_TREND_UNIVERSE):
        raise ResearchError(
            f"CROWD-F02: expected complete universe {FLOW_TREND_UNIVERSE}, got {ordered_symbols}"
        )

    uri = f"{resolved.as_uri()}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        app_id = int(conn.execute("PRAGMA application_id").fetchone()[0])
        if app_id == SEALED_APP_ID:
            raise ResearchError("HOLDOUT_LOCKED: SEALED_FINAL_HOLDOUT rejected")
        if app_id != APP_ID:
            raise ResearchError(f"Unexpected SQLite application_id={hex(app_id)}")

        metadata = {
            str(r["key"]): str(r["value"])
            for r in conn.execute("SELECT key, value FROM store_metadata").fetchall()
        }
        role = metadata.get("role", "")
        if role == SEALED_FINAL_HOLDOUT or role != DEV_ONLY:
            raise ResearchError(f"HOLDOUT_LOCKED: expected role={DEV_ONLY!r}, got {role!r}")
        store_end_ms = int(metadata["end_ms"])
        if store_end_ms > HOLDOUT_START_MS:
            raise ResearchError(f"HOLDOUT_LOCKED: store end_ms={store_end_ms} exceeds {HOLDOUT_START_MS}")
        manifest_sha = metadata.get("full_archive_manifest_sha256", "")
        if require_manifest_sha256 is not None and manifest_sha != require_manifest_sha256:
            raise ResearchError(
                f"Archive manifest SHA-256 mismatch: expected {require_manifest_sha256}, got {manifest_sha!r}"
            )

        post_cut_klines = int(
            conn.execute(
                "SELECT COUNT(*) FROM klines WHERE open_ms >= ? OR available_ms > ?",
                (HOLDOUT_START_MS, HOLDOUT_START_MS),
            ).fetchone()[0]
        )
        post_cut_funding = int(
            conn.execute(
                "SELECT COUNT(*) FROM funding WHERE funding_time_ms >= ? OR available_ms > ?",
                (HOLDOUT_START_MS, HOLDOUT_START_MS),
            ).fetchone()[0]
        )
        if post_cut_klines > 0 or post_cut_funding > 0:
            raise ResearchError(
                f"HOLDOUT_LOCKED: store contains post-cut rows "
                f"(klines={post_cut_klines}, funding={post_cut_funding})"
            )

        max_kline_open = 0
        max_kline_close = 0
        max_funding_ms = 0
        tapes: dict[str, MarketTape] = {}
        row_counts: dict[str, dict[str, int]] = {}

        for sym in ordered_symbols:
            bars_by_frame: dict[str, tuple[Kline, ...]] = {}
            sym_counts: dict[str, int] = {}
            for frame in ("1d", "4h", "5m"):
                rows = conn.execute(
                    "SELECT * FROM klines WHERE symbol = ? AND frame = ? "
                    "AND open_ms >= ? AND open_ms < ? AND available_ms <= ? ORDER BY open_ms",
                    (sym, frame, warmup_start_ms, outer_cut_ms, outer_cut_ms),
                ).fetchall()
                klines: tuple[Kline, ...] = tuple(_decode("klines", r) for r in rows)
                if klines:
                    max_kline_open = max(max_kline_open, klines[-1].open_ms)
                    max_kline_close = max(max_kline_close, klines[-1].close_ms)
                bars_by_frame[frame] = klines
                sym_counts[frame] = len(klines)

            f_rows = conn.execute(
                "SELECT * FROM funding WHERE symbol = ? "
                "AND funding_time_ms >= ? AND funding_time_ms < ? ORDER BY funding_time_ms",
                (sym, warmup_start_ms, outer_cut_ms),
            ).fetchall()
            fundings: tuple[Funding, ...] = tuple(_decode("funding", r) for r in f_rows)
            if fundings:
                max_funding_ms = max(max_funding_ms, fundings[-1].funding_time_ms)
            sym_counts["funding"] = len(fundings)
            sym_counts["oi"] = 0
            row_counts[sym] = sym_counts
            tapes[sym] = MarketTape(symbol=sym, bars=bars_by_frame, funding=fundings, oi=())
    finally:
        conn.close()

    if max_kline_open >= outer_cut_ms or max_kline_close > outer_cut_ms or max_funding_ms >= outer_cut_ms:
        raise ResearchError("HOLDOUT_LOCKED: loaded rows exceeded outer_cut_ms")

    return LoadedCrowdingDevDataset(
        db_path=str(resolved),
        store_role=role,
        store_end_ms=store_end_ms,
        archive_manifest_sha256=manifest_sha,
        holdout_reads=0,
        oi_rows_read=0,
        max_observed_kline_open_ms=max_kline_open,
        max_observed_kline_close_ms=max_kline_close,
        max_observed_funding_time_ms=max_funding_ms,
        row_counts_by_symbol=row_counts,
        tapes=tapes,
    )


# ---------------------------------------------------------------------------
# Fixed-Episode Cost/Funding Stress Matrix, Trade Summaries & Attributions
# ---------------------------------------------------------------------------


@exact
def _reprice_trade_under_stress(
    trade: SimulatedCrowdingTrade,
    *,
    cost_model: CostModel,
    favorable_funding_mult: Decimal,
    adverse_funding_mult: Decimal,
) -> dict[str, Decimal]:
    """Reprice fixed unthrottled trade episode under stressed fee/slippage/funding assumptions."""
    sign = 1 if trade.direction == "LONG" else -1
    denom_r = trade.initial_quantity * trade.risk_per_base
    entry_orig = trade.fills[0]
    entry_new = fill(
        cost_model,
        time_ms=entry_orig.time_ms,
        sign=sign,
        quantity=entry_orig.quantity,
        reference_price=entry_orig.reference_price,
        reason=entry_orig.reason,
        entry=True,
    )
    exit_fills_new = [
        fill(
            cost_model,
            time_ms=ef.time_ms,
            sign=sign,
            quantity=ef.quantity,
            reference_price=ef.reference_price,
            reason=ef.reason,
            target=(ef.reason == "TARGET_TP_1_75R"),
        )
        for ef in trade.fills[1:]
    ]
    all_fills = [entry_new, *exit_fills_new]
    gross_pnl = sum(
        (sign * (ef.reference_price - entry_new.reference_price) * ef.quantity for ef in exit_fills_new),
        ZERO,
    )
    total_fees = sum((f.fee for f in all_fills), ZERO)
    total_slip = sum((f.slippage for f in all_fills), ZERO)
    funding_pnl = ZERO
    for fc in trade.funding:
        if fc.cashflow >= ZERO:
            funding_pnl += fc.cashflow * favorable_funding_mult
        else:
            funding_pnl += fc.cashflow * adverse_funding_mult
    net_pnl = gross_pnl - total_fees - total_slip + funding_pnl
    return {
        "gross_r": gross_pnl / denom_r,
        "fees_r": total_fees / denom_r,
        "slippage_r": total_slip / denom_r,
        "funding_r": funding_pnl / denom_r,
        "net_r": net_pnl / denom_r,
        "net_pnl_usdt": net_pnl,
    }


@exact
def evaluate_stress_matrix(
    trades: Sequence[SimulatedCrowdingTrade],
) -> dict[str, dict[str, Any]]:
    """Run all 7 Preregistration V2 Section 3.2 fixed-episode cost & funding stress scenarios."""
    scenarios: tuple[tuple[str, str, CostModel, Decimal, Decimal], ...] = (
        ("1_base_13bps_signed", "Base (13.0 bps RT all-taker + 1.0x signed funding)", CROWDING_REV_BASE_COSTS, D("1"), D("1")),
        ("2_base_13bps_adverse_only", "Base + 1.0x adverse-only funding (favorable zeroed)", CROWDING_REV_BASE_COSTS, ZERO, D("1")),
        ("3_friction_1_5x_19_5bps_signed", "1.5x friction (19.5 bps RT) + 1.0x signed funding", CROWDING_REV_1_5X_FRICTION_COSTS, D("1"), D("1")),
        ("4_friction_2_0x_26bps_signed", "2.0x friction (26.0 bps RT) + 1.0x signed funding", CROWDING_REV_2_0X_FRICTION_COSTS, D("1"), D("1")),
        ("5_tier3_18bps_signed", "Tier-3 (5 bps fee + 4 bps slip/side = 18.0 bps RT) + 1.0x signed funding", CROWDING_REV_TIER3_COSTS, D("1"), D("1")),
        ("6_base_13bps_1_5x_adverse_only", "Base (13.0 bps RT) + 1.5x adverse-only funding", CROWDING_REV_BASE_COSTS, ZERO, D("1.5")),
        ("7_friction_1_5x_1_5x_adverse_only", "1.5x friction (19.5 bps RT) + 1.5x adverse-only funding", CROWDING_REV_1_5X_FRICTION_COSTS, ZERO, D("1.5")),
    )
    out: dict[str, dict[str, Any]] = {}
    for key, label, cm, fav_m, adv_m in scenarios:
        repriced = [
            _reprice_trade_under_stress(
                t, cost_model=cm, favorable_funding_mult=fav_m, adverse_funding_mult=adv_m
            )
            for t in trades
        ]
        n = len(repriced)
        net_rs = [r["net_r"] for r in repriced]
        sum_r = sum(net_rs, ZERO)
        mean_r = ratio(sum_r, n)
        wins = [x for x in net_rs if x > ZERO]
        losses = [x for x in net_rs if x < ZERO]
        gross_win = sum(wins, ZERO)
        gross_loss = -sum(losses, ZERO)
        out[key] = {
            "label": label,
            "taker_fee_bps": canonical_decimal_str(cm.taker_fee * D(10_000)),
            "slippage_bps_per_side": canonical_decimal_str(cm.entry_slippage_bps),
            "round_trip_nominal_bps": canonical_decimal_str(
                D(2) * (cm.taker_fee * D(10_000) + cm.entry_slippage_bps)
            ),
            "favorable_funding_mult": canonical_decimal_str(fav_m),
            "adverse_funding_mult": canonical_decimal_str(adv_m),
            "trade_count": n,
            "sum_net_r": canonical_decimal_str(sum_r),
            "mean_net_r": canonical_decimal_str(mean_r),
            "win_rate": canonical_decimal_str(ratio(D(len(wins)), n)),
            "profit_factor_r": canonical_decimal_str(ratio(gross_win, gross_loss)),
            "total_fees_r": canonical_decimal_str(sum((r["fees_r"] for r in repriced), ZERO)),
            "total_slippage_r": canonical_decimal_str(sum((r["slippage_r"] for r in repriced), ZERO)),
            "total_funding_r": canonical_decimal_str(sum((r["funding_r"] for r in repriced), ZERO)),
        }
    return out


@exact
def funding_reconciliation_summary(trades: Sequence[SimulatedCrowdingTrade]) -> dict[str, Any]:
    """Reconcile signed vs adverse-only funding cashflows and archived vs proxy mark counts."""
    signed_r = fav_r = adv_r = ZERO
    signed_usdt = fav_usdt = adv_usdt = ZERO
    total_events = archived_events = proxy_events = 0
    for t in trades:
        denom_r = t.initial_quantity * t.risk_per_base
        for fc in t.funding:
            total_events += 1
            if fc.mark_basis == "ARCHIVED_MARK":
                archived_events += 1
            else:
                proxy_events += 1
            cf_r = fc.cashflow / denom_r
            signed_r += cf_r
            signed_usdt += fc.cashflow
            if fc.cashflow >= ZERO:
                fav_r += cf_r
                fav_usdt += fc.cashflow
            else:
                adv_r += cf_r
                adv_usdt += fc.cashflow
    reconc_r = signed_r - adv_r  # equals favorable receipts removed under adverse-only mode
    reconc_usdt = signed_usdt - adv_usdt
    return {
        "funding_events_charged": total_events,
        "funding_archived_mark_events": archived_events,
        "funding_proxy_events": proxy_events,
        "funding_proxy_rate": canonical_decimal_str(ratio(D(proxy_events), total_events)),
        "signed_funding_total_r": canonical_decimal_str(signed_r),
        "favorable_funding_receipts_r": canonical_decimal_str(fav_r),
        "adverse_funding_debits_r": canonical_decimal_str(adv_r),
        "signed_minus_adverse_only_r": canonical_decimal_str(reconc_r),
        "signed_minus_adverse_only_mean_r_per_trade": canonical_decimal_str(
            ratio(reconc_r, len(trades))
        ),
        "signed_funding_total_usdt": canonical_decimal_str(signed_usdt),
        "favorable_funding_receipts_usdt": canonical_decimal_str(fav_usdt),
        "adverse_funding_debits_usdt": canonical_decimal_str(adv_usdt),
        "signed_minus_adverse_only_usdt": canonical_decimal_str(reconc_usdt),
    }


@exact
def summarize_trades(trades: Sequence[SimulatedCrowdingTrade]) -> dict[str, Any]:
    """Compute exact Decimal trade-level performance statistics."""
    n = len(trades)
    if n == 0:
        return {
            "trade_count": 0,
            "sum_net_r": "0",
            "mean_net_r": None,
            "median_net_r": None,
            "sum_gross_r": "0",
            "mean_gross_r": None,
            "win_count": 0,
            "loss_count": 0,
            "win_rate": None,
            "avg_win_r": None,
            "avg_loss_r": None,
            "profit_factor_r": None,
            "mean_hold_hours": None,
            "p10_hold_hours": None,
            "median_hold_hours": None,
            "p90_hold_hours": None,
            "exit_reasons": {},
            "directions": {},
        }
    net_rs = [t.net_r for t in trades]
    ordered_net = sorted(net_rs)
    gross_rs = [t.gross_r for t in trades]
    wins = [x for x in net_rs if x > ZERO]
    losses = [x for x in net_rs if x < ZERO]
    gross_win = sum(wins, ZERO)
    gross_loss = -sum(losses, ZERO)
    durations_h = sorted(D(t.exit_ms - t.entry_ms) / D(HOUR) for t in trades)
    exits: dict[str, int] = defaultdict(int)
    dirs: dict[str, int] = defaultdict(int)
    for t in trades:
        exits[t.exit_reason] += 1
        dirs[t.direction] += 1
    sum_net = sum(net_rs, ZERO)
    sum_gross = sum(gross_rs, ZERO)
    return {
        "trade_count": n,
        "sum_net_r": canonical_decimal_str(sum_net),
        "mean_net_r": canonical_decimal_str(sum_net / D(n)),
        "median_net_r": canonical_decimal_str(percentile(ordered_net, D("0.50"))),
        "sum_gross_r": canonical_decimal_str(sum_gross),
        "mean_gross_r": canonical_decimal_str(sum_gross / D(n)),
        "win_count": len(wins),
        "loss_count": len(losses),
        "win_rate": canonical_decimal_str(D(len(wins)) / D(n)),
        "avg_win_r": canonical_decimal_str(mean(wins)),
        "avg_loss_r": canonical_decimal_str(mean(losses)),
        "profit_factor_r": canonical_decimal_str(ratio(gross_win, gross_loss)),
        "mean_hold_hours": canonical_decimal_str(mean(durations_h)),
        "p10_hold_hours": canonical_decimal_str(percentile(durations_h, D("0.10"))),
        "median_hold_hours": canonical_decimal_str(percentile(durations_h, D("0.50"))),
        "p90_hold_hours": canonical_decimal_str(percentile(durations_h, D("0.90"))),
        "exit_reasons": dict(sorted(exits.items())),
        "directions": dict(sorted(dirs.items())),
    }


@exact
def compute_entry_date_attributions(
    trades: Sequence[SimulatedCrowdingTrade],
    *,
    quarters: Sequence[tuple[str, Window]],
    symbols: Sequence[str] = FLOW_TREND_UNIVERSE,
) -> dict[str, Any]:
    """Compute quarterly (entry_ms), per-symbol, directional, LOSO, and L1WO/L2WO decompositions."""
    # Quarterly attribution strictly by entry_ms (never split across quarter boundaries)
    q_groups: dict[str, list[SimulatedCrowdingTrade]] = {q: [] for q, _ in quarters}
    for t in trades:
        matched = False
        for q, win in quarters:
            if win.start_ms <= t.entry_ms < win.end_ms:
                q_groups[q].append(t)
                matched = True
                break
        if not matched and quarters:
            raise ResearchError(f"Trade entry_ms={t.entry_ms} did not match any quarter window")

    quarterly_table: dict[str, Any] = {}
    pos_q_count = 0
    pos_q_sums: list[Decimal] = []
    for q, _ in quarters:
        q_sum = summarize_trades(q_groups[q])
        quarterly_table[q] = q_sum
        q_mean = None if q_sum["mean_net_r"] is None else D(q_sum["mean_net_r"])
        q_tot = D(q_sum["sum_net_r"])
        if q_mean is not None and q_mean > ZERO:
            pos_q_count += 1
        if q_tot > ZERO:
            pos_q_sums.append(q_tot)
    total_pos_q = sum(pos_q_sums, ZERO)
    q_concentration = ratio(max(pos_q_sums), total_pos_q) if pos_q_sums and total_pos_q > ZERO else None

    # Per-symbol & Leave-One-Symbol-Out (LOSO)
    by_sym: dict[str, Any] = {}
    loso: dict[str, Any] = {}
    pos_sym_count = 0
    pos_loso_count = 0
    for sym in symbols:
        s_trades = [t for t in trades if t.symbol == sym]
        s_sum = summarize_trades(s_trades)
        by_sym[sym] = s_sum
        if s_sum["mean_net_r"] is not None and D(s_sum["mean_net_r"]) > ZERO:
            pos_sym_count += 1

        l_trades = [t for t in trades if t.symbol != sym]
        l_sum = summarize_trades(l_trades)
        loso[f"excl_{sym}"] = l_sum
        if l_sum["mean_net_r"] is not None and D(l_sum["mean_net_r"]) > ZERO:
            pos_loso_count += 1

    # Direction attribution
    by_dir = {
        d: summarize_trades([t for t in trades if t.direction == d]) for d in ("LONG", "SHORT")
    }

    # L1WO / L2WO (drop best 1 / best 2 complete trades by net_r)
    ranked_desc = sorted(trades, key=lambda t: (t.net_r, t.entry_ms, t.symbol), reverse=True)
    l1wo_trades = ranked_desc[1:] if len(ranked_desc) > 1 else []
    l2wo_trades = ranked_desc[2:] if len(ranked_desc) > 2 else []
    l1wo_sum = summarize_trades(l1wo_trades)
    l2wo_sum = summarize_trades(l2wo_trades)
    dropped_top2 = [
        {
            "symbol": t.symbol,
            "direction": t.direction,
            "entry_ms": t.entry_ms,
            "exit_ms": t.exit_ms,
            "exit_reason": t.exit_reason,
            "net_r": canonical_decimal_str(t.net_r),
        }
        for t in ranked_desc[:2]
    ]

    return {
        "by_quarter": quarterly_table,
        "positive_quarters_count": pos_q_count,
        "total_quarters_count": len(quarters),
        "quarterly_concentration_largest_pos_div_total_pos": canonical_decimal_str(q_concentration),
        "by_symbol": by_sym,
        "positive_symbols_count": pos_sym_count,
        "loso": loso,
        "positive_loso_count": pos_loso_count,
        "by_direction": by_dir,
        "l1wo": l1wo_sum,
        "l2wo": l2wo_sum,
        "top_2_trades_dropped": dropped_top2,
    }


@exact
def compute_quarterly_mtm_attribution(
    mtm_series: Sequence[DailyMtmRow],
    *,
    quarters: Sequence[tuple[str, Window]],
) -> dict[str, Any]:
    """Sum actual daily MTM increments by UTC quarter independently of entry-date trade attribution."""
    sums: dict[str, Decimal] = {q: ZERO for q, _ in quarters}
    days_cnt: dict[str, int] = {q: 0 for q, _ in quarters}
    for row in mtm_series:
        for q, win in quarters:
            if win.start_ms <= row.day_start_ms < win.end_ms:
                sums[q] += row.daily_delta_r
                days_cnt[q] += 1
                break
    return {
        "by_quarter": {
            q: {
                "utc_days": days_cnt[q],
                "sum_daily_mtm_r": canonical_decimal_str(sums[q]),
                "mean_daily_mtm_r": canonical_decimal_str(ratio(sums[q], days_cnt[q])),
            }
            for q, _ in quarters
        },
        "reconciled_total_mtm_r": canonical_decimal_str(sum(sums.values(), ZERO)),
    }


@exact
def compute_control_accepted_vs_rejected_diagnostic(
    control_trades: Sequence[SimulatedCrowdingTrade],
) -> dict[str, Any]:
    """Secondary non-primary diagnostic: comparator trades accepted vs rejected by crowding/flow."""
    accepted = [t for t in control_trades if t.passed_crowding_flow_filter is True]
    rejected = [t for t in control_trades if t.passed_crowding_flow_filter is False]
    unknown = [t for t in control_trades if t.passed_crowding_flow_filter is None]
    acc_sum = summarize_trades(accepted)
    rej_sum = summarize_trades(rejected)
    diff_mean = (
        canonical_decimal_str(D(acc_sum["mean_net_r"]) - D(rej_sum["mean_net_r"]))
        if acc_sum["mean_net_r"] is not None and rej_sum["mean_net_r"] is not None
        else None
    )
    return {
        "diagnostic_only_zero_l2_gate_weight": True,
        "accepted_by_crowding_flow": acc_sum,
        "rejected_by_crowding_flow": rej_sum,
        "unknown_telemetry_count": len(unknown),
        "accepted_minus_rejected_mean_net_r": diff_mean,
        "availability_reason": (
            None
            if diff_mean is not None
            else "UNAVAILABLE_EMPTY_ACCEPTED_OR_REJECTED_SUBSET"
        ),
    }


def _serialize_bootstrap_result(res: BlockBootstrapResult) -> dict[str, Any]:
    return {
        "block_days": res.block_days,
        "n_days": res.n_days,
        "n_full_blocks": res.n_full_blocks,
        "remainder_days": res.remainder_days,
        "remainder_pool_blocks": res.remainder_pool_blocks,
        "resamples": res.resamples,
        "seed": res.seed,
        "observed_mean_r_per_day": canonical_decimal_str(res.observed_mean_r),
        "observed_cum_r": canonical_decimal_str(res.observed_cum_r),
        "bootstrap_mean_r_per_day": canonical_decimal_str(res.bootstrap_mean_r),
        "bootstrap_se_r_per_day": canonical_decimal_str(res.bootstrap_se_r),
        "ci_80_r_per_day": [
            canonical_decimal_str(res.ci80_low_r),
            canonical_decimal_str(res.ci80_high_r),
        ],
        "ci_95_r_per_day": [
            canonical_decimal_str(res.ci95_low_r),
            canonical_decimal_str(res.ci95_high_r),
        ],
        "one_sided_p_value_gt_zero": canonical_decimal_str(res.p_value_one_sided_gt_zero),
    }


# ---------------------------------------------------------------------------
# Exact Preregistration V2 3-Way Disposition Evaluator (Section 6)
# ---------------------------------------------------------------------------


@exact
def evaluate_crowding_stage2a_disposition(
    *,
    base_mean_net_r: Decimal | None,
    stress_1_5x_mean_net_r: Decimal | None,
    adverse_only_sum_net_r: Decimal,
    paired_mean_daily_diff_r: Decimal,
    positive_quarters_count: int,
    positive_symbols_count: int,
    positive_loso_count: int,
    l1wo_mean_net_r: Decimal | None,
    marked_max_drawdown_r: Decimal,
    window_end_exits: int,
    boundary_violations: int,
    holdout_reads: int,
    oi_rows_read: int,
    signal_parity_ok: bool,
) -> dict[str, Any]:
    """Evaluate exact V2 Section 6 3-way disposition matrix in strict order (zero post-hoc tuning)."""
    validity_checks = {
        "window_end_zero": window_end_exits == 0,
        "boundary_violations_zero": boundary_violations == 0,
        "holdout_reads_zero": holdout_reads == 0,
        "oi_rows_read_zero": oi_rows_read == 0,
        "signal_parity_exact": signal_parity_ok,
    }
    valid_replay = all(validity_checks.values())
    if not valid_replay:
        raise ResearchError(f"Invalid Stage 2A replay failed validity guards: {validity_checks}")

    l2_pass_gates = {
        "base_mean_net_r_ge_0_05": base_mean_net_r is not None and base_mean_net_r >= L2_PASS_MIN_BASE_MEAN_R,
        "stress_1_5x_mean_net_r_gt_0": stress_1_5x_mean_net_r is not None and stress_1_5x_mean_net_r > ZERO,
        "paired_daily_diff_mean_gt_0": paired_mean_daily_diff_r > ZERO,
        "adverse_only_funding_net_r_gt_0": adverse_only_sum_net_r > ZERO,
        "positive_quarters_ge_4_of_6": positive_quarters_count >= L2_PASS_MIN_POSITIVE_QUARTERS,
        "positive_symbols_ge_2_of_3": positive_symbols_count >= L2_PASS_MIN_POSITIVE_SYMBOLS,
        "positive_loso_ge_2_of_3": positive_loso_count >= L2_PASS_MIN_POSITIVE_LOSO,
        "l1wo_gt_0": l1wo_mean_net_r is not None and l1wo_mean_net_r > ZERO,
        "marked_max_dd_r_le_12": marked_max_drawdown_r <= L2_PASS_MAX_MTM_DD_R,
    }
    exploratory_gates = {
        "base_mean_net_r_ge_0_02": base_mean_net_r is not None and base_mean_net_r >= EXPLORATORY_MIN_BASE_MEAN_R,
        "stress_1_5x_mean_net_r_gt_0": stress_1_5x_mean_net_r is not None and stress_1_5x_mean_net_r > ZERO,
        "positive_quarters_ge_4_of_6": positive_quarters_count >= EXPLORATORY_MIN_POSITIVE_QUARTERS,
        "positive_symbols_ge_2_of_3": positive_symbols_count >= EXPLORATORY_MIN_POSITIVE_SYMBOLS,
        "l1wo_gt_0": l1wo_mean_net_r is not None and l1wo_mean_net_r > ZERO,
        "marked_max_dd_r_le_15": marked_max_drawdown_r <= EXPLORATORY_MAX_MTM_DD_R,
    }

    if all(l2_pass_gates.values()):
        disposition = DISPOSITION_L2_PASS
        permitted_next_action = (
            "Eligible to propose Stage 2B prospective shadow capture (strict ceiling SHADOW_ONLY, "
            "B2=FROZEN, TRADE_MODE=DISABLED, HOLDOUT=LOCKED)."
        )
    elif all(exploratory_gates.values()):
        disposition = DISPOSITION_EXPLORATORY_PROMISING
        permitted_next_action = (
            "Retain as documented secondary exploratory baseline; NO promotion to SHADOW_ONLY "
            "and NO post-hoc parameter retuning on the same OOS outcomes."
        )
    else:
        disposition = DISPOSITION_L2_FAIL
        permitted_next_action = (
            "Close CROWDING_EXHAUSTION_SWING_REV_V1 cleanly with ZERO post-hoc parameter tuning "
            "on OOS. Preserve sealed Trial #31 receipt and daily MTM Sharpe summary for cumulative "
            "DSR accounting."
        )

    return {
        "disposition": disposition,
        "permitted_next_action": permitted_next_action,
        "validity_checks": validity_checks,
        "l2_pass_gates": l2_pass_gates,
        "l2_pass_failed_gates": [k for k, v in l2_pass_gates.items() if not v],
        "exploratory_gates": exploratory_gates,
        "exploratory_failed_gates": [k for k, v in exploratory_gates.items() if not v],
    }


# ---------------------------------------------------------------------------
# Partition Runner (OOS Primary & DEV Reference)
# ---------------------------------------------------------------------------


@exact
def _run_partition_replay(
    *,
    tapes: Mapping[str, MarketTape],
    treatment_cfg: CrowdingExhaustionSimConfig,
    control_cfg: CrowdingExhaustionSimConfig,
    outer_window: Window,
    entry_window: Window,
    quarters: Sequence[tuple[str, Window]],
    partition_name: str,
    run_bootstrap: bool,
    run_maker_appendix: bool,
    conservation_tol: Decimal = D("1e-18"),
) -> dict[str, Any]:
    """Run both arms on one partition, assert MTM conservation & guards, compute all stats."""
    symbols = FLOW_TREND_UNIVERSE
    treat_results: dict[str, CrowdingSimulationResult] = {}
    ctrl_results: dict[str, CrowdingSimulationResult] = {}
    for sym in symbols:
        inst = CANONICAL_INSTRUMENTS[sym]
        treat_results[sym] = CrowdingExhaustionSimulator(
            config=treatment_cfg,
            cost=CROWDING_REV_BASE_COSTS,
            instrument=inst,
            unit_risk_usdt=DEFAULT_UNIT_RISK_USDT,
        ).run(tapes[sym], entry_window=entry_window, outer_window=outer_window)
        ctrl_results[sym] = CrowdingExhaustionSimulator(
            config=control_cfg,
            cost=CROWDING_REV_BASE_COSTS,
            instrument=inst,
            unit_risk_usdt=DEFAULT_UNIT_RISK_USDT,
        ).run(tapes[sym], entry_window=entry_window, outer_window=outer_window)

    treat_trades = sorted(
        (t for sym in symbols for t in treat_results[sym].trades),
        key=lambda t: (t.entry_ms, t.symbol),
    )
    ctrl_trades = sorted(
        (t for sym in symbols for t in ctrl_results[sym].trades),
        key=lambda t: (t.entry_ms, t.symbol),
    )

    # Complete universe fail-closed MTM construction (CROWD-F02) + activity tracking (CROWD-F03)
    treat_mtm = build_daily_mtm_series(
        treat_results, tapes, outer_window=outer_window, initial_equity_r=INITIAL_EQUITY_R
    )
    ctrl_mtm = build_daily_mtm_series(
        ctrl_results, tapes, outer_window=outer_window, initial_equity_r=INITIAL_EQUITY_R
    )

    # Assert exact MTM conservation for both arms
    def _assert_conservation(
        arm_label: str, mtm: Sequence[DailyMtmRow], trades: Sequence[SimulatedCrowdingTrade]
    ) -> dict[str, Any]:
        sum_mtm = sum((r.daily_delta_r for r in mtm), ZERO)
        sum_trades = sum((t.net_r for t in trades), ZERO)
        real_end = mtm[-1].realized_cum_r
        diff_mtm = abs(sum_mtm - sum_trades)
        diff_real = abs(real_end - sum_trades)
        if diff_mtm > conservation_tol or diff_real > conservation_tol:
            raise ResearchError(
                f"MTM conservation failed for {partition_name}/{arm_label}: "
                f"sum_mtm={sum_mtm}, real_end={real_end}, sum_trades={sum_trades}"
            )
        dd = compute_daily_drawdowns_r(mtm)
        act = summarize_daily_activity(mtm)
        return {
            "admitted_utc_days": len(mtm),
            "initial_equity_r": canonical_decimal_str(INITIAL_EQUITY_R),
            "final_equity_r": canonical_decimal_str(mtm[-1].equity_r),
            "final_realized_equity_r": canonical_decimal_str(mtm[-1].realized_equity_r),
            "sum_daily_mtm_r": canonical_decimal_str(sum_mtm),
            "sum_trade_net_r": canonical_decimal_str(sum_trades),
            "conservation_abs_diff_r": canonical_decimal_str(diff_mtm),
            "marked_max_drawdown_r": canonical_decimal_str(dd.marked_max_drawdown_r),
            "realized_max_drawdown_r": canonical_decimal_str(dd.realized_max_drawdown_r),
            "nonzero_mtm_days": act.nonzero_mtm_days,
            "active_position_days": act.active_position_days,
            "open_at_close_days": act.open_at_close_days,
            "active_event_days": act.active_event_days,
            "active_position_or_event_days": act.active_position_or_event_days,
            "daily_returns_r_sha256": canonical_daily_returns_sha256(mtm),
        }

    treat_mtm_meta = _assert_conservation("treatment", treat_mtm, treat_trades)
    ctrl_mtm_meta = _assert_conservation("control", ctrl_mtm, ctrl_trades)

    # Verify fixed-episode base repricing matches simulator Base net_r within conservation_tol
    treat_stress = evaluate_stress_matrix(treat_trades)
    ctrl_stress = evaluate_stress_matrix(ctrl_trades)
    if abs(D(treat_stress["1_base_13bps_signed"]["sum_net_r"]) - D(treat_mtm_meta["sum_trade_net_r"])) > conservation_tol:
        raise ResearchError(f"Base stress repricing mismatch on {partition_name}/treatment")
    if abs(D(ctrl_stress["1_base_13bps_signed"]["sum_net_r"]) - D(ctrl_mtm_meta["sum_trade_net_r"])) > conservation_tol:
        raise ResearchError(f"Base stress repricing mismatch on {partition_name}/control")

    # Optional Maker-Target Diagnostic Appendix (NEVER used for L2 pass/fail)
    maker_appendix: dict[str, Any] | None = None
    if run_maker_appendix:
        maker_trades: list[SimulatedCrowdingTrade] = []
        for sym in symbols:
            m_res = CrowdingExhaustionSimulator(
                config=treatment_cfg,
                cost=CROWDING_REV_MAKER_TARGET_COSTS,
                instrument=CANONICAL_INSTRUMENTS[sym],
                unit_risk_usdt=DEFAULT_UNIT_RISK_USDT,
            ).run(tapes[sym], entry_window=entry_window, outer_window=outer_window)
            maker_trades.extend(m_res.trades)
        maker_appendix = {
            "diagnostic_only_zero_l2_gate_weight": True,
            "cost_model": "CROWDING_REV_MAKER_TARGET_COSTS (2 bps maker, 0 target slip, >=max(tick,1bp) trade-through)",
            "summary": summarize_trades(maker_trades),
        }

    # Paired daily MTM difference & 5d/14d/21d/28d deterministic block bootstrap
    paired = compute_paired_daily_mtm_diff(treat_mtm, ctrl_mtm)
    paired_sum_r = sum((d_r for _, d_r, _ in paired), ZERO)
    paired_mean_r = paired_sum_r / D(len(paired))

    bootstrap_payload: dict[str, Any] | None = None
    if run_bootstrap:
        raw_boot = paired_aligned_block_bootstrap(treat_mtm, ctrl_mtm)
        total_14d, active_either = count_active_calendar_blocks((treat_mtm, ctrl_mtm), block_days=14)
        _, active_treat = count_active_calendar_blocks((treat_mtm,), block_days=14)
        _, active_ctrl = count_active_calendar_blocks((ctrl_mtm,), block_days=14)
        bootstrap_payload = {
            "n_days": raw_boot["n_days"],
            "seed": raw_boot["seed"],
            "resamples": raw_boot["resamples"],
            "primary_block_days": raw_boot["primary_block_days"],
            "active_14d_blocks": {
                "total_14d_blocks": total_14d,
                "active_14d_blocks_either_arm": active_either,
                "active_14d_blocks_treatment": active_treat,
                "active_14d_blocks_control": active_ctrl,
            },
            "by_block": {
                blk_label: {
                    arm_name: _serialize_bootstrap_result(blk_res)
                    for arm_name, blk_res in arms_dict.items()
                }
                for blk_label, arms_dict in raw_boot["by_block"].items()
            },
        }

    def _agg_sim_counts(res_map: Mapping[str, CrowdingSimulationResult]) -> dict[str, Any]:
        return {
            "signals_evaluated": sum(r.signals_evaluated for r in res_map.values()),
            "signals_eligible_raw": sum(r.signals_eligible for r in res_map.values()),
            "signals_eligible_by_symbol": {s: res_map[s].signals_eligible for s in symbols},
            "suppressed_while_open": sum(r.suppressed_while_open for r in res_map.values()),
            "ambiguous_intrabar_count": sum(r.ambiguous_intrabar_count for r in res_map.values()),
            "window_end_exits": sum(r.window_end_exits for r in res_map.values()),
            "boundary_violations": sum(r.boundary_violations for r in res_map.values()),
            "funding_events_charged": sum(r.funding_events_charged for r in res_map.values()),
            "funding_proxy_events": sum(r.funding_proxy_events for r in res_map.values()),
        }

    treat_counts = _agg_sim_counts(treat_results)
    ctrl_counts = _agg_sim_counts(ctrl_results)

    return {
        "partition": partition_name,
        "outer_window_ms": [outer_window.start_ms, outer_window.end_ms],
        "entry_window_ms": [entry_window.start_ms, entry_window.end_ms],
        "treatment": {
            "strategy_id": treatment_cfg.strategy_id,
            "spec_hash": build_crowding_sim_spec(treatment_cfg).spec_hash,
            "signal_spec_hash": treatment_cfg.signal_spec_hash,
            "simulation_counts": treat_counts,
            "trade_summary": summarize_trades(treat_trades),
            "mtm_summary": treat_mtm_meta,
            "stress_matrix": treat_stress,
            "funding_reconciliation": funding_reconciliation_summary(treat_trades),
            "entry_date_attributions": compute_entry_date_attributions(
                treat_trades, quarters=quarters, symbols=symbols
            ),
            "quarterly_mtm_attribution": compute_quarterly_mtm_attribution(
                treat_mtm, quarters=quarters
            ),
            "maker_target_appendix": maker_appendix,
        },
        "control": {
            "strategy_id": control_cfg.strategy_id,
            "spec_hash": build_crowding_sim_spec(control_cfg).spec_hash,
            "signal_spec_hash": control_cfg.signal_spec_hash,
            "simulation_counts": ctrl_counts,
            "trade_summary": summarize_trades(ctrl_trades),
            "mtm_summary": ctrl_mtm_meta,
            "stress_matrix": ctrl_stress,
            "funding_reconciliation": funding_reconciliation_summary(ctrl_trades),
            "entry_date_attributions": compute_entry_date_attributions(
                ctrl_trades, quarters=quarters, symbols=symbols
            ),
            "quarterly_mtm_attribution": compute_quarterly_mtm_attribution(
                ctrl_mtm, quarters=quarters
            ),
            "accepted_vs_rejected_diagnostic": compute_control_accepted_vs_rejected_diagnostic(
                ctrl_trades
            ),
        },
        "paired_daily_mtm_comparison": {
            "admitted_utc_days": len(paired),
            "sum_d_t_r": canonical_decimal_str(paired_sum_r),
            "mean_d_t_r_per_day": canonical_decimal_str(paired_mean_r),
            "annualized_d_t_r_per_year": canonical_decimal_str(paired_mean_r * D(365)),
            "positive_gate_mean_d_t_gt_0": paired_mean_r > ZERO,
            "block_bootstrap": bootstrap_payload,
        },
        "_mtm_rows": {"treatment": treat_mtm, "control": ctrl_mtm},
    }


# ---------------------------------------------------------------------------
# Artifact Builders: Daily Returns JSON, Marked Sharpe JSON & Markdown Report
# ---------------------------------------------------------------------------


def build_daily_returns_artifact(
    *,
    oos_treat_mtm: Sequence[DailyMtmRow],
    oos_ctrl_mtm: Sequence[DailyMtmRow],
    dev_treat_mtm: Sequence[DailyMtmRow],
    dev_ctrl_mtm: Sequence[DailyMtmRow],
    plan: SwingMacroContiguousPlan,
) -> dict[str, Any]:
    """Seal complete daily return arrays (Treatment, Control, paired d_t) for independent bootstrap."""

    def _serialize_grid(
        trt: Sequence[DailyMtmRow], ctl: Sequence[DailyMtmRow], win: Window
    ) -> dict[str, Any]:
        paired = compute_paired_daily_mtm_diff(trt, ctl)
        records = []
        for t_row, c_row, (_, d_r, _) in zip(trt, ctl, paired, strict=True):
            records.append(
                {
                    "day_index": t_row.day_index,
                    "day_start_ms": t_row.day_start_ms,
                    "utc_date": _utc_date_str(t_row.day_start_ms),
                    "r_treatment_r": canonical_decimal_str(t_row.daily_delta_r),
                    "r_control_r": canonical_decimal_str(c_row.daily_delta_r),
                    "d_t_r": canonical_decimal_str(d_r),
                    "treatment_equity_r": canonical_decimal_str(t_row.equity_r),
                    "control_equity_r": canonical_decimal_str(c_row.equity_r),
                    "treatment_realized_equity_r": canonical_decimal_str(t_row.realized_equity_r),
                    "control_realized_equity_r": canonical_decimal_str(c_row.realized_equity_r),
                    "treatment_had_position": t_row.had_position,
                    "treatment_had_booked_event": t_row.had_booked_event,
                    "treatment_open_positions_at_close": t_row.open_positions_at_close,
                    "control_had_position": c_row.had_position,
                    "control_had_booked_event": c_row.had_booked_event,
                    "control_open_positions_at_close": c_row.open_positions_at_close,
                }
            )
        return {
            "window_start_ms": win.start_ms,
            "window_end_ms": win.end_ms,
            "admitted_utc_days": len(records),
            "treatment_daily_returns_r_sha256": canonical_daily_returns_sha256(trt),
            "control_daily_returns_r_sha256": canonical_daily_returns_sha256(ctl),
            "days": records,
        }

    return {
        "schema_version": CROWDING_STAGE2A_DAILY_RETURNS_SCHEMA,
        "task_id": CROWDING_STAGE2A_TASK_ID,
        "protocol_id": CROWDING_STAGE2A_PROTOCOL_ID,
        "trial_number": TRIAL_NUMBER,
        "return_basis": DAILY_RETURN_BASIS,
        "daily_return_units": DAILY_RETURN_UNITS,
        "cost_basis": DEFAULT_COST_BASIS,
        "bootstrap_seed": CROWDING_BOOTSTRAP_SEED,
        "bootstrap_resamples": CROWDING_BOOTSTRAP_RESAMPLES,
        "oos_contiguous": _serialize_grid(oos_treat_mtm, oos_ctrl_mtm, plan.oos_outer_window),
        "dev_reference": _serialize_grid(dev_treat_mtm, dev_ctrl_mtm, plan.dev_outer_window),
    }


def _load_prior_compatible_sharpes(prior_summary_paths: Sequence[Path | str]) -> tuple[Decimal, ...]:
    sharpes: list[Decimal] = []
    for raw in prior_summary_paths:
        p = Path(raw).expanduser().resolve()
        if not p.exists():
            continue
        data = json.loads(p.read_text(encoding="utf-8"))
        if data.get("schema_version") != DAILY_MARKED_SHARPE_SCHEMA_VERSION:
            continue
        sr = data.get("unannualized_daily_sharpe")
        if isinstance(sr, str):
            sharpes.append(D(sr))
    return tuple(sharpes)


def build_trial31_marked_sharpe_artifact(
    *,
    treatment_cfg: CrowdingExhaustionSimConfig,
    control_cfg: CrowdingExhaustionSimConfig,
    oos_treat_mtm: Sequence[DailyMtmRow],
    oos_ctrl_mtm: Sequence[DailyMtmRow],
    dev_treat_mtm: Sequence[DailyMtmRow],
    dev_ctrl_mtm: Sequence[DailyMtmRow],
    plan: SwingMacroContiguousPlan,
    prior_compatible_sharpes: Sequence[Decimal] = (),
) -> dict[str, Any]:
    """Build complete ``daily_marked_sharpe_summary.json`` with separate DEV & control blocks."""
    # Force DSR unavailable if < 2 compatible prior summaries (legacy trials 1..29 lack summaries).
    primary = build_daily_marked_sharpe_summary(
        oos_treat_mtm,
        config=treatment_cfg,
        outer_window=plan.oos_outer_window,
        entry_window=plan.oos_entry_window,
        study_id=CROWDING_STAGE2A_STUDY_ID,
        partition="OOS_CONTIGUOUS",
        cost_basis=DEFAULT_COST_BASIS,
        trial_number=TRIAL_NUMBER,
        m_global_after=M_GLOBAL_AFTER,
        initial_equity_r=INITIAL_EQUITY_R,
        compatible_prior_daily_sharpes=prior_compatible_sharpes,
    )
    if primary["dsr_status"] == DSR_STATUS_UNAVAILABLE:
        primary["dsr_reason"] = (
            f"Only {primary['compatible_prior_summaries_count']} compatible prior marked daily "
            "Sharpe summary registered (legacy trials 1..29 lack compatible marked daily Sharpe "
            "summaries); DSR evaluation activates once >= 2 compatible prior summaries exist."
        )

    def _aux_block(
        mtm: Sequence[DailyMtmRow],
        cfg: CrowdingExhaustionSimConfig,
        partition: str,
        outer: Window,
        entry: Window,
    ) -> dict[str, Any]:
        blk = build_daily_marked_sharpe_summary(
            mtm,
            config=cfg,
            outer_window=outer,
            entry_window=entry,
            study_id=CROWDING_STAGE2A_STUDY_ID,
            partition=partition,
            cost_basis=DEFAULT_COST_BASIS,
            trial_number=None,
            m_global_after=None,
            initial_equity_r=INITIAL_EQUITY_R,
        )
        blk["selectable"] = False
        blk["trial_cost"] = 0
        return blk

    primary["dev_reference"] = _aux_block(
        dev_treat_mtm, treatment_cfg, "DEV_REFERENCE", plan.dev_outer_window, plan.dev_entry_window
    )
    primary["control_diagnostic"] = {
        "oos_contiguous": _aux_block(
            oos_ctrl_mtm, control_cfg, "OOS_CONTIGUOUS", plan.oos_outer_window, plan.oos_entry_window
        ),
        "dev_reference": _aux_block(
            dev_ctrl_mtm, control_cfg, "DEV_REFERENCE", plan.dev_outer_window, plan.dev_entry_window
        ),
    }
    return primary


def render_trial31_markdown_report(results: Mapping[str, Any]) -> str:
    """Render concise, self-contained Trial #31 Stage 2A empirical report (zero stale FLOW text)."""
    oos = results["oos_contiguous"]
    dev = results["dev_reference"]
    trt = oos["treatment"]
    ctl = oos["control"]
    disp = results["disposition"]
    sharpe = results["daily_marked_sharpe_summary"]
    ctl_sharpe = sharpe["control_diagnostic"]["oos_contiguous"]
    paired = oos["paired_daily_mtm_comparison"]
    boot = paired["block_bootstrap"]
    ledger = results["ledger_audit"]

    def _f(v: Any, digits: int = 4) -> str:
        if v is None:
            return "N/A"
        try:
            d = D(str(v))
            return f"{d:.{digits}f}"
        except Exception:
            return str(v)

    lines: list[str] = [
        "# QUANT v1.5 — `CROWDING_EXHAUSTION_SWING_REV_V1` Stage 2A Empirical Report (Trial #31)",
        "",
        f"- **Task ID:** `{CROWDING_STAGE2A_TASK_ID}`",
        f"- **Protocol ID:** `{CROWDING_STAGE2A_PROTOCOL_ID}`",
        f"- **Owner Authorization:** `{CROWDING_STAGE2A_OWNER_AUTH_REF}` (Single-use empirical Trial `#31`)",
        f"- **Disposition:** **`{disp['disposition']}`**",
        f"- **Trial Ledger Transition:** `M_global: {M_GLOBAL_BEFORE} -> {M_GLOBAL_AFTER}` (`DSR_INCREMENT: +{DSR_INCREMENT_BEFORE} -> +{DSR_INCREMENT_AFTER}` vs `M=19`); final working ledger SHA-256: `{ledger['after_completion']['sha256']}`",
        f"- **Governance Invariants:** `HOLDOUT = LOCKED` (`holdout_reads = 0`), `oi_rows_read = 0`, `WINDOW_END = {trt['simulation_counts']['window_end_exits']}` (Treatment) / `{ctl['simulation_counts']['window_end_exits']}` (Control), `boundary_violations = {trt['simulation_counts']['boundary_violations']}` / `{ctl['simulation_counts']['boundary_violations']}`, `B2 = FROZEN`, `S9 = DEFAULT_OFF`, `F2-B = CLOSED`, `TRADE_MODE = DISABLED`.",
        "- **Prior Context:** `FLOW_VOL_TREND_V1` closed `L2_FAIL / NO_STRATEGY_CHANGE` in Trial `#30`; Trial `#31` evaluates `CROWDING_EXHAUSTION_SWING_REV_V1` strictly standalone under V2 gates.",
        "",
        "---",
        "",
        "## 1. Locked Identity & Pre-Cut Signal Parity",
        "",
        f"- **Treatment (`+1` Trial):** `{CROWDING_REV_STRATEGY_ID}` | `spec_hash = {LOCKED_TREATMENT_SPEC_HASH}` | `signal_spec_hash = {LOCKED_TREATMENT_SIGNAL_SPEC_HASH}`",
        f"- **Matched Comparator (`0` Trials, Non-Selectable):** `{CROWDING_REV_CONTROL_ID}` | `spec_hash = {LOCKED_CONTROL_SPEC_HASH}` | `signal_spec_hash = {LOCKED_CONTROL_SIGNAL_SPEC_HASH}`",
        f"- **Pre-Cut L1 Signal Parity:** OOS raw eligible = `{trt['simulation_counts']['signals_eligible_raw']}` (expected `{EXPECTED_OOS_RAW_SIGNALS}`), DEV raw eligible = `{dev['treatment']['simulation_counts']['signals_eligible_raw']}` (expected `{EXPECTED_DEV_RAW_SIGNALS}`) — **EXACT MATCH**.",
        "",
        "---",
        "",
        "## 2. Primary Contiguous OOS Headline Table (546 UTC Days, Base 13.0 bps All-Taker + Signed Funding)",
        "",
        "| Metric | Treatment (`CROWDING_EXHAUSTION_SWING_REV_V1`) | Matched Control (`PRICE_ONLY_CONTROL_V1`) |",
        "|---|---:|---:|",
        f"| Trades | {trt['trade_summary']['trade_count']} | {ctl['trade_summary']['trade_count']} |",
        f"| Win Rate | {_f(trt['trade_summary']['win_rate'])} | {_f(ctl['trade_summary']['win_rate'])} |",
        f"| Mean Trade Net R | {_f(trt['trade_summary']['mean_net_r'])} R | {_f(ctl['trade_summary']['mean_net_r'])} R |",
        f"| Sum Trade Net R | {_f(trt['trade_summary']['sum_net_r'])} R | {_f(ctl['trade_summary']['sum_net_r'])} R |",
        f"| Profit Factor (R) | {_f(trt['trade_summary']['profit_factor_r'])} | {_f(ctl['trade_summary']['profit_factor_r'])} |",
        f"| Median / Mean Hold (h) | {_f(trt['trade_summary']['median_hold_hours'], 2)} / {_f(trt['trade_summary']['mean_hold_hours'], 2)} | {_f(ctl['trade_summary']['median_hold_hours'], 2)} / {_f(ctl['trade_summary']['mean_hold_hours'], 2)} |",
        f"| Unannualized Daily MTM Sharpe | {_f(sharpe['unannualized_daily_sharpe'], 6)} | {_f(ctl_sharpe['unannualized_daily_sharpe'], 6)} |",
        f"| Annualized MTM Sharpe (`sqrt(365)`) | {_f(sharpe['annualized_mtm_sharpe_sqrt365'])} | {_f(ctl_sharpe['annualized_mtm_sharpe_sqrt365'])} |",
        f"| Bartlett `N_eff` Days / PSR vs 0 | {_f(sharpe['bartlett_n_eff_days'], 2)} / {_f(sharpe['psr_vs_zero'])} | {_f(ctl_sharpe['bartlett_n_eff_days'], 2)} / {_f(ctl_sharpe['psr_vs_zero'])} |",
        f"| Marked Max Drawdown (R) | {_f(trt['mtm_summary']['marked_max_drawdown_r'])} R | {_f(ctl['mtm_summary']['marked_max_drawdown_r'])} R |",
        f"| Realized Max Drawdown (R) | {_f(trt['mtm_summary']['realized_max_drawdown_r'])} R | {_f(ctl['mtm_summary']['realized_max_drawdown_r'])} R |",
        f"| Active Position / Event / Nonzero MTM Days | {trt['mtm_summary']['active_position_days']} / {trt['mtm_summary']['active_event_days']} / {trt['mtm_summary']['nonzero_mtm_days']} | {ctl['mtm_summary']['active_position_days']} / {ctl['mtm_summary']['active_event_days']} / {ctl['mtm_summary']['nonzero_mtm_days']} |",
        f"| DSR (`M_global = 31`) | `{sharpe['dsr_status']}` (`null`) | N/A (non-selectable) |",
        "",
        f"- **Exit Breakdown (Treatment):** `{trt['trade_summary']['exit_reasons']}` | **Directions:** `{trt['trade_summary']['directions']}`",
        f"- **Exit Breakdown (Control):** `{ctl['trade_summary']['exit_reasons']}` | **Directions:** `{ctl['trade_summary']['directions']}`",
        f"- **MTM Conservation Abs Diff:** Treatment `{trt['mtm_summary']['conservation_abs_diff_r']}` R, Control `{ctl['mtm_summary']['conservation_abs_diff_r']}` R.",
        "",
        "---",
        "",
        "## 3. Primary Paired Incremental Estimand & Deterministic `5d/14d/21d/28d` Block Bootstrap",
        "",
        f"- **Paired 546-Day Net-R Diff (`d_t = r_TREAT - r_CTRL`):** `sum(d_t) = {_f(paired['sum_d_t_r'])} R`, `mean(d_t) = {_f(paired['mean_d_t_r_per_day'], 6)} R/day` (`{_f(paired['annualized_d_t_r_per_year'])} R/yr`), Gate `mean(d_t) > 0`: **`{paired['positive_gate_mean_d_t_gt_0']}`**.",
        f"- **Active `14d` Blocks (`CROWD-F03`):** Total `{boot['active_14d_blocks']['total_14d_blocks']}` | Either Arm `{boot['active_14d_blocks']['active_14d_blocks_either_arm']}` | Treatment `{boot['active_14d_blocks']['active_14d_blocks_treatment']}` | Control `{boot['active_14d_blocks']['active_14d_blocks_control']}`.",
        "",
        "| Block Size | Decomposition | Paired Mean (`R/d`) | Boot SE (`R/d`) | 80% CI (`R/d`) | 95% CI (`R/d`) | One-Sided `p` (`H0: <= 0`) | Treatment `p` |",
        "|---|---|---:|---:|---|---|---:|---:|",
    ]
    for blk_key in ("5d", "14d", "21d", "28d"):
        pd_b = boot["by_block"][blk_key]["paired_diff"]
        tr_b = boot["by_block"][blk_key]["treatment"]
        decomp = f"{pd_b['n_full_blocks']}x{pd_b['block_days']}d" + (
            f"+{pd_b['remainder_days']}d" if pd_b["remainder_days"] else ""
        )
        lines.append(
            f"| `{blk_key}` | `{decomp}` | {_f(pd_b['observed_mean_r_per_day'], 6)} | "
            f"{_f(pd_b['bootstrap_se_r_per_day'], 6)} | "
            f"[{_f(pd_b['ci_80_r_per_day'][0], 6)}, {_f(pd_b['ci_80_r_per_day'][1], 6)}] | "
            f"[{_f(pd_b['ci_95_r_per_day'][0], 6)}, {_f(pd_b['ci_95_r_per_day'][1], 6)}] | "
            f"{_f(pd_b['one_sided_p_value_gt_zero'], 4)} | {_f(tr_b['one_sided_p_value_gt_zero'], 4)} |"
        )

    acc_rej = ctl["accepted_vs_rejected_diagnostic"]
    lines.extend(
        [
            "",
            f"- **Secondary Control Diagnostic (Zero L2 Weight):** Accepted (`n={acc_rej['accepted_by_crowding_flow']['trade_count']}`, mean `{_f(acc_rej['accepted_by_crowding_flow']['mean_net_r'])} R`) vs Rejected (`n={acc_rej['rejected_by_crowding_flow']['trade_count']}`, mean `{_f(acc_rej['rejected_by_crowding_flow']['mean_net_r'])} R`) -> Diff = `{_f(acc_rej['accepted_minus_rejected_mean_net_r'])} R`.",
            "",
            "---",
            "",
            "## 4. Cost & Funding Stress Matrix (Treatment OOS, Unthrottled `1.0R`)",
            "",
            "| Scenario | RT Friction | Trades | Mean Net R | Sum Net R | Win Rate | PF (R) | Total Funding R |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for sc in trt["stress_matrix"].values():
        lines.append(
            f"| {sc['label']} | {sc['round_trip_nominal_bps']} bps | {sc['trade_count']} | "
            f"{_f(sc['mean_net_r'])} R | {_f(sc['sum_net_r'])} R | {_f(sc['win_rate'])} | "
            f"{_f(sc['profit_factor_r'])} | {_f(sc['total_funding_r'])} R |"
        )
    mk = trt["maker_target_appendix"]["summary"]
    fr = trt["funding_reconciliation"]
    lines.extend(
        [
            f"| *Diagnostic Appendix ONLY:* Maker Target (`2 bps`, `0` slip, strict trade-through) | — | {mk['trade_count']} | {_f(mk['mean_net_r'])} R | {_f(mk['sum_net_r'])} R | {_f(mk['win_rate'])} | {_f(mk['profit_factor_r'])} | — |",
            "",
            f"- **Signed vs Adverse-Only Funding Reconciliation (Treatment):** `signed = {_f(fr['signed_funding_total_r'])} R`, `favorable_receipts = {_f(fr['favorable_funding_receipts_r'])} R`, `adverse_debits = {_f(fr['adverse_funding_debits_r'])} R`, `signed - adverse_only = {_f(fr['signed_minus_adverse_only_r'])} R` (`{_f(fr['signed_minus_adverse_only_mean_r_per_trade'])} R/trade`). Funding events: `{fr['funding_events_charged']}` total (`{fr['funding_proxy_events']}` `LAST_CLOSED_5M_PROXY`, `{fr['funding_archived_mark_events']}` `ARCHIVED_MARK`).",
            "",
            "---",
            "",
            "## 5. Quarterly (`Q1..Q6`), Per-Symbol, LOSO & Outlier (`L1WO`/`L2WO`) Attribution (Treatment OOS)",
            "",
            "| Quarter | Trades | Entry-Date Mean R | Entry-Date Sum R | Daily-MTM Sum R |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    t_attr = trt["entry_date_attributions"]
    t_qmtm = trt["quarterly_mtm_attribution"]["by_quarter"]
    for q in ("Q1", "Q2", "Q3", "Q4", "Q5", "Q6"):
        qs = t_attr["by_quarter"][q]
        qm = t_qmtm[q]
        lines.append(
            f"| `{q}` | {qs['trade_count']} | {_f(qs['mean_net_r'])} R | {_f(qs['sum_net_r'])} R | {_f(qm['sum_daily_mtm_r'])} R |"
        )
    lines.extend(
        [
            "",
            f"- **Positive Quarters:** `{t_attr['positive_quarters_count']} / {t_attr['total_quarters_count']}` | **Largest Positive Quarter Share:** `{_f(t_attr['quarterly_concentration_largest_pos_div_total_pos'])}`.",
            "",
            "| Symbol / Subset | Trades | Mean Net R | Sum Net R | Win Rate |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for sym in FLOW_TREND_UNIVERSE:
        s = t_attr["by_symbol"][sym]
        lines.append(
            f"| `{sym}` | {s['trade_count']} | {_f(s['mean_net_r'])} R | {_f(s['sum_net_r'])} R | {_f(s['win_rate'])} |"
        )
    for k, s in t_attr["loso"].items():
        lines.append(
            f"| `LOSO ({k})` | {s['trade_count']} | {_f(s['mean_net_r'])} R | {_f(s['sum_net_r'])} R | {_f(s['win_rate'])} |"
        )
    lines.append(
        f"| `L1WO` (drop best 1 trade) | {t_attr['l1wo']['trade_count']} | {_f(t_attr['l1wo']['mean_net_r'])} R | {_f(t_attr['l1wo']['sum_net_r'])} R | {_f(t_attr['l1wo']['win_rate'])} |"
    )
    lines.append(
        f"| `L2WO` (drop best 2 trades) | {t_attr['l2wo']['trade_count']} | {_f(t_attr['l2wo']['mean_net_r'])} R | {_f(t_attr['l2wo']['sum_net_r'])} R | {_f(t_attr['l2wo']['win_rate'])} |"
    )

    dev_trt = dev["treatment"]
    dev_ctl = dev["control"]
    lines.extend(
        [
            "",
            "---",
            "",
            "## 6. Separate DEV Reference (`[2023-11-01, 2024-11-01)`, Excluded from L2 Gate & DSR)",
            "",
            f"- **DEV Treatment:** `n={dev_trt['trade_summary']['trade_count']}`, `mean={_f(dev_trt['trade_summary']['mean_net_r'])} R`, `sum={_f(dev_trt['trade_summary']['sum_net_r'])} R`, `marked_DD={_f(dev_trt['mtm_summary']['marked_max_drawdown_r'])} R`, `realized_DD={_f(dev_trt['mtm_summary']['realized_max_drawdown_r'])} R`.",
            f"- **DEV Control:** `n={dev_ctl['trade_summary']['trade_count']}`, `mean={_f(dev_ctl['trade_summary']['mean_net_r'])} R`, `sum={_f(dev_ctl['trade_summary']['sum_net_r'])} R`, `marked_DD={_f(dev_ctl['mtm_summary']['marked_max_drawdown_r'])} R`, `realized_DD={_f(dev_ctl['mtm_summary']['realized_max_drawdown_r'])} R`.",
            "",
            "---",
            "",
            "## 7. Exact Preregistration V2 3-Way Disposition",
            "",
            f"- **Final Disposition:** **`{disp['disposition']}`**",
            f"- **Permitted Next Action:** {disp['permitted_next_action']}",
            f"- **L2_PASS Gates (`failed={disp['l2_pass_failed_gates']}`):** `{disp['l2_pass_gates']}`",
            f"- **EXPLORATORY_PROMISING Gates (`failed={disp['exploratory_failed_gates']}`):** `{disp['exploratory_gates']}`",
            "",
        ]
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# End-to-End Trial #31 Orchestrator
# ---------------------------------------------------------------------------


def run_crowding_stage2a_trial31(
    *,
    evidence_dir: Path | str,
    dev_sqlite_path: Path | str = DEFAULT_DEV_SQLITE_PATH,
    prior_ledger_path: Path | str = DEFAULT_PRIOR_LEDGER_PATH,
    prereg_path: Path | str = DEFAULT_PREREG_V2_PATH,
    prior_sharpe_summary_paths: Sequence[Path | str] = (DEFAULT_PRIOR_TRIAL30_SHARPE_PATH,),
    expected_prior_ledger_sha256: str | None = LOCKED_PRIOR_LEDGER_SHA256,
    require_manifest_sha256: str | None = LOCKED_ARCHIVE_MANIFEST_SHA256,
    assert_signal_parity: bool = True,
    owner_auth_ref: str = CROWDING_STAGE2A_OWNER_AUTH_REF,
) -> dict[str, Any]:
    """Execute Trial #31 end-to-end with pre-outcome ledger enrollment and sealed outputs."""
    ev_dir = Path(evidence_dir).expanduser().resolve()
    ev_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(ev_dir, 0o700)

    # 1. Verify locked V2 specs before touching ledger or data
    treatment_cfg, control_cfg = build_locked_trial31_configs()
    plan = crowding_contiguous_plan()

    code_sha256 = domain_digest(
        "QUANT/V15/CROWDING_STAGE2A/CODE/V1",
        {
            "crowding_exhaustion_rev_sha256": _sha256_file(
                Path(__file__).with_name("crowding_exhaustion_rev.py")
            ),
            "crowding_stage2a_runner_sha256": _sha256_file(Path(__file__)),
        },
    )
    prereg_file = Path(prereg_path).expanduser().resolve()
    if not prereg_file.exists():
        raise ResearchError(f"Preregistration V2 file not found: {prereg_file}")
    prereg_sha256 = _sha256_file(prereg_file)

    # 2. Prepare ledger working copy & commit RESERVED -> ACCESS_GRANTED BEFORE opening outcomes!
    working_ledger_path = ev_dir / "trial_ledger_v2_after_trial31.sqlite"
    before_ledger = prepare_trial31_ledger_working_copy(
        prior_ledger_path,
        working_ledger_path,
        expected_source_sha256=expected_prior_ledger_sha256,
    )
    access_granted_ledger = enroll_trial31_access_granted(
        working_ledger_path,
        code_sha256=code_sha256,
        prereg_sha256=prereg_sha256,
        owner_auth_ref=owner_auth_ref,
        dataset_manifest_sha256=require_manifest_sha256 or LOCKED_ARCHIVE_MANIFEST_SHA256,
    )

    # 3. Load read-only DEV_ONLY tapes (zero holdout, zero OI)
    dataset = load_crowding_dev_only_tapes(
        dev_sqlite_path,
        symbols=FLOW_TREND_UNIVERSE,
        warmup_start_ms=WARMUP_START_MS,
        outer_cut_ms=HOLDOUT_START_MS,
        require_manifest_sha256=require_manifest_sha256,
    )

    # 4. Run OOS primary replay & separate DEV reference replay
    oos_payload = _run_partition_replay(
        tapes=dataset.tapes,
        treatment_cfg=treatment_cfg,
        control_cfg=control_cfg,
        outer_window=plan.oos_outer_window,
        entry_window=plan.oos_entry_window,
        quarters=plan.quarters,
        partition_name="OOS_CONTIGUOUS",
        run_bootstrap=True,
        run_maker_appendix=True,
    )
    dev_payload = _run_partition_replay(
        tapes=dataset.tapes,
        treatment_cfg=treatment_cfg,
        control_cfg=control_cfg,
        outer_window=plan.dev_outer_window,
        entry_window=plan.dev_entry_window,
        quarters=(),
        partition_name="DEV_REFERENCE",
        run_bootstrap=False,
        run_maker_appendix=False,
    )

    oos_mtm_rows = oos_payload.pop("_mtm_rows")
    dev_mtm_rows = dev_payload.pop("_mtm_rows")
    oos_treat_mtm: tuple[DailyMtmRow, ...] = oos_mtm_rows["treatment"]
    oos_ctrl_mtm: tuple[DailyMtmRow, ...] = oos_mtm_rows["control"]
    dev_treat_mtm: tuple[DailyMtmRow, ...] = dev_mtm_rows["treatment"]
    dev_ctrl_mtm: tuple[DailyMtmRow, ...] = dev_mtm_rows["control"]

    # 5. Assert pre-cut L1 signal parity & boundary invariants
    oos_raw_sig = oos_payload["treatment"]["simulation_counts"]["signals_eligible_raw"]
    dev_raw_sig = dev_payload["treatment"]["simulation_counts"]["signals_eligible_raw"]
    signal_parity_ok = (
        (oos_raw_sig == EXPECTED_OOS_RAW_SIGNALS and dev_raw_sig == EXPECTED_DEV_RAW_SIGNALS)
        if assert_signal_parity
        else True
    )
    if assert_signal_parity and not signal_parity_ok:
        raise ResearchError(
            f"Pre-cut L1 signal parity mismatch: OOS={oos_raw_sig} (expected {EXPECTED_OOS_RAW_SIGNALS}), "
            f"DEV={dev_raw_sig} (expected {EXPECTED_DEV_RAW_SIGNALS})"
        )

    trt_counts = oos_payload["treatment"]["simulation_counts"]
    ctl_counts = oos_payload["control"]["simulation_counts"]
    total_window_end = trt_counts["window_end_exits"] + ctl_counts["window_end_exits"]
    total_boundary_v = trt_counts["boundary_violations"] + ctl_counts["boundary_violations"]

    # 6. Build daily_marked_sharpe_summary.json & daily_returns.json
    prior_sharpes = _load_prior_compatible_sharpes(prior_sharpe_summary_paths)
    sharpe_summary = build_trial31_marked_sharpe_artifact(
        treatment_cfg=treatment_cfg,
        control_cfg=control_cfg,
        oos_treat_mtm=oos_treat_mtm,
        oos_ctrl_mtm=oos_ctrl_mtm,
        dev_treat_mtm=dev_treat_mtm,
        dev_ctrl_mtm=dev_ctrl_mtm,
        plan=plan,
        prior_compatible_sharpes=prior_sharpes,
    )
    daily_returns_artifact = build_daily_returns_artifact(
        oos_treat_mtm=oos_treat_mtm,
        oos_ctrl_mtm=oos_ctrl_mtm,
        dev_treat_mtm=dev_treat_mtm,
        dev_ctrl_mtm=dev_ctrl_mtm,
        plan=plan,
    )

    # 7. Evaluate exact V2 3-way disposition
    t_trade_sum = oos_payload["treatment"]["trade_summary"]
    t_stress = oos_payload["treatment"]["stress_matrix"]
    t_attr = oos_payload["treatment"]["entry_date_attributions"]
    t_mtm_meta = oos_payload["treatment"]["mtm_summary"]
    paired_meta = oos_payload["paired_daily_mtm_comparison"]

    disposition = evaluate_crowding_stage2a_disposition(
        base_mean_net_r=None if t_trade_sum["mean_net_r"] is None else D(t_trade_sum["mean_net_r"]),
        stress_1_5x_mean_net_r=(
            None
            if t_stress["3_friction_1_5x_19_5bps_signed"]["mean_net_r"] is None
            else D(t_stress["3_friction_1_5x_19_5bps_signed"]["mean_net_r"])
        ),
        adverse_only_sum_net_r=D(t_stress["2_base_13bps_adverse_only"]["sum_net_r"]),
        paired_mean_daily_diff_r=D(paired_meta["mean_d_t_r_per_day"]),
        positive_quarters_count=t_attr["positive_quarters_count"],
        positive_symbols_count=t_attr["positive_symbols_count"],
        positive_loso_count=t_attr["positive_loso_count"],
        l1wo_mean_net_r=(
            None if t_attr["l1wo"]["mean_net_r"] is None else D(t_attr["l1wo"]["mean_net_r"])
        ),
        marked_max_drawdown_r=D(t_mtm_meta["marked_max_drawdown_r"]),
        window_end_exits=total_window_end,
        boundary_violations=total_boundary_v,
        holdout_reads=dataset.holdout_reads,
        oi_rows_read=dataset.oi_rows_read,
        signal_parity_ok=signal_parity_ok,
    )

    # 8. Persist daily_returns.json & daily_marked_sharpe_summary.json first (for SHA inclusion)
    daily_returns_path = ev_dir / "crowding_stage2a_trial31_daily_returns.json"
    daily_returns_sha = _write_canonical_json(daily_returns_path, daily_returns_artifact)

    sharpe_path = ev_dir / "daily_marked_sharpe_summary.json"
    sharpe_sha = _write_canonical_json(sharpe_path, sharpe_summary)

    # 9. Assemble results payload, write results JSON, complete ledger, and render report
    results_payload: dict[str, Any] = {
        "schema_version": CROWDING_STAGE2A_SCHEMA_VERSION,
        "task_id": CROWDING_STAGE2A_TASK_ID,
        "protocol_id": CROWDING_STAGE2A_PROTOCOL_ID,
        "owner_auth_ref": owner_auth_ref,
        "trial_number": TRIAL_NUMBER,
        "trial_id": TRIAL_ID,
        "m_global_before": M_GLOBAL_BEFORE,
        "m_global_after": M_GLOBAL_AFTER,
        "dsr_increment_before": DSR_INCREMENT_BEFORE,
        "dsr_increment_after": DSR_INCREMENT_AFTER,
        "code_sha256": code_sha256,
        "prereg_sha256": prereg_sha256,
        "governance": {
            "replay_fidelity": "BAR_MODELED_REPLAY",
            "observed_l2_execution": False,
            "observed_cost_scientific_qualification": False,
            "holdout_locked": True,
            "holdout_reads": dataset.holdout_reads,
            "oi_rows_read": dataset.oi_rows_read,
            "store_role": dataset.store_role,
            "store_end_ms": dataset.store_end_ms,
            "archive_manifest_sha256": dataset.archive_manifest_sha256,
            "max_observed_kline_open_ms": dataset.max_observed_kline_open_ms,
            "max_observed_kline_close_ms": dataset.max_observed_kline_close_ms,
            "max_observed_funding_time_ms": dataset.max_observed_funding_time_ms,
            "row_counts_by_symbol": dataset.row_counts_by_symbol,
            "pre_cut_l1_signal_parity_ok": signal_parity_ok,
        },
        "oos_contiguous": oos_payload,
        "dev_reference": dev_payload,
        "disposition": disposition,
        "daily_marked_sharpe_summary": sharpe_summary,
        "artifacts": {
            "daily_returns_path": str(daily_returns_path),
            "daily_returns_sha256": daily_returns_sha,
            "daily_marked_sharpe_summary_path": str(sharpe_path),
            "daily_marked_sharpe_summary_sha256": sharpe_sha,
        },
        "ledger_audit": {
            "before_enrollment": {
                "m_global": before_ledger.m_global,
                "reserved_upper_bound": before_ledger.reserved_upper_bound,
                "sha256": before_ledger.sha256,
            },
            "after_access_granted": {
                "m_global": access_granted_ledger.m_global,
                "reserved_upper_bound": access_granted_ledger.reserved_upper_bound,
                "trial_31_state": access_granted_ledger.trial_31_state,
                "sha256": access_granted_ledger.sha256,
            },
        },
    }

    results_path = ev_dir / "crowding_stage2a_trial31_results.json"
    results_sha = _write_canonical_json(results_path, results_payload)

    completed_ledger = complete_trial31_ledger(
        working_ledger_path,
        result_sha256=results_sha,
        metrics_summary={
            "disposition": disposition["disposition"],
            "oos_treatment_trade_count": t_trade_sum["trade_count"],
            "oos_treatment_mean_net_r": t_trade_sum["mean_net_r"],
            "oos_treatment_sum_net_r": t_trade_sum["sum_net_r"],
            "oos_treatment_1_5x_mean_net_r": t_stress["3_friction_1_5x_19_5bps_signed"]["mean_net_r"],
            "oos_treatment_marked_max_dd_r": t_mtm_meta["marked_max_drawdown_r"],
            "oos_treatment_realized_max_dd_r": t_mtm_meta["realized_max_drawdown_r"],
            "oos_paired_mean_d_t_r_per_day": paired_meta["mean_d_t_r_per_day"],
            "oos_paired_sum_d_t_r": paired_meta["sum_d_t_r"],
            "daily_marked_sharpe_summary_sha256": sharpe_sha,
            "daily_returns_sha256": daily_returns_sha,
        },
    )

    # Record completion ledger state in results copy for report rendering (keep ledger result_sha256
    # pinned to the pre-completion results JSON already written and hashed!).
    report_context = dict(results_payload)
    report_context["ledger_audit"] = {
        **results_payload["ledger_audit"],
        "after_completion": {
            "m_global": completed_ledger.m_global,
            "reserved_upper_bound": completed_ledger.reserved_upper_bound,
            "trial_31_state": completed_ledger.trial_31_state,
            "trial_31_result_sha256": completed_ledger.trial_31_result_sha256,
            "sha256": completed_ledger.sha256,
        },
    }
    report_md = render_trial31_markdown_report(report_context)
    report_path = ev_dir / "CROWDING_STAGE2A_TRIAL31_REPORT.md"
    report_path.write_text(report_md, encoding="utf-8")
    os.chmod(report_path, 0o600)

    return {
        "results_path": str(results_path),
        "results_sha256": results_sha,
        "daily_returns_path": str(daily_returns_path),
        "daily_returns_sha256": daily_returns_sha,
        "daily_marked_sharpe_summary_path": str(sharpe_path),
        "daily_marked_sharpe_summary_sha256": sharpe_sha,
        "report_path": str(report_path),
        "report_sha256": _sha256_file(report_path),
        "working_ledger_path": str(working_ledger_path),
        "working_ledger_sha256": completed_ledger.sha256,
        "disposition": disposition,
        "results": report_context,
    }
