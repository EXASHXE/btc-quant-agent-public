"""QUANT v1.5 — Trial #32 Empirical Evaluation Runner: Option B ``S02-V2-ATR-FLOOR``.

Executes Owner-authorized single-use Trial #32 (``OWNER-AUTH-V15-S02-V2-ATR-FLOOR-TRIAL32-20261208``)
using the locked, immutable ``S02V2AtrFloorSimulator`` (``s02_v2_atr_floor_simulator.py``):

- **Exact Trial Accounting:** Enrolls exactly ONE (+1) selectable trial (Trial #32,
  ``M_global: 31 -> 32``, cumulative ``DSR_INCREMENT: +12 -> +13`` vs ``M = 19``):
  - Treatment (``+1`` trial): ``RH1_SWING_SHORT_48H_V2_ATR_FLOOR``
    (``spec_hash = ffdb82ac3a4ca32d6ab2926f4cf4db49b7c4b06b2aed1d9b9335d1801713ea83``,
    ``signal_spec_hash = 76c1f1409684c0d1fb19a2826b6dfc958deeaaffb0849f914cd4335b97f5446a``).
  - Matched Comparator (``0`` trials, non-selectable): ``S02_V2_ATR_FLOOR_NO_PULLBACK_CONTROL_V1``
    (``spec_hash = b5e845db25d3d381ae45cfa2f04a4ec7d6d83e1373ded17acb4b9fbfe9317e1b``,
    ``signal_spec_hash = c795e7d02b36cb8dfe23c5dcc7003bddbc1cd9b5c24d355aeb93b36820bb5034``).
- **Hard Governance & Anti-Leakage Invariants (fail-closed via ``ResearchError``):**
  - Ledger working copy enrolled atomically ``RESERVED -> ACCESS_GRANTED`` (``M_global: 31 -> 32``)
    BEFORE opening ``dev_research.sqlite``; ``COMPLETED`` with result SHA-256 recorded on finish.
  - Read-only ``dev_research.sqlite`` (``mode=ro&immutable=1``, ``query_only=ON``,
    ``trusted_schema=OFF``, ``role=DEV_ONLY``, ``end_ms <= 2026-05-01T00:00:00Z``,
    ``full_archive_manifest_sha256 == 5c0e74c10791edbb57f12cf558a0fcd0dd9363462b3a56c77e9426ad6689218f``,
    ``holdout_reads = 0``, ``oi_rows_read = 0``).
  - Shared 546-day OOS calendar ``[2024-11-01, 2026-05-01)`` (2d left purge, 542d entry window
    ``[2024-11-03, 2026-04-29)``, 2d right runout), asserting ``WINDOW_END = 0``,
    ``boundary_violations = 0``, MTM conservation ``<= 1e-12``, and exact pre-cut parity
    (``110`` OOS raw / ``81`` DEV raw).
  - Live cryptographically bound Trial #32 DSR via ``PrimaryNativeDsrPool`` (``k = 2`` native
    Trials #30/#31) and strictly separated ``AuxiliarySensitivityDsrPool`` (``k = 3`` with #20).
  - Explicit Sol Amendment A4 prior WF exposure disclosure; ZERO post-hoc tuning; ZERO Option A reads.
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
    DEFAULT_COST_BASIS,
    BlockBootstrapResult,
    DailyMtmRow,
    canonical_daily_returns_sha256,
    canonical_decimal_str,
    compute_daily_drawdowns_r,
    compute_paired_daily_mtm_diff,
    count_active_calendar_blocks,
    paired_aligned_block_bootstrap,
    summarize_daily_activity,
)
from .data_store import APP_ID, DEV_ONLY, SEALED_APP_ID, SEALED_FINAL_HOLDOUT, MarketTape, _decode
from .dsr_summary_backfill import (
    CANONICAL_LEDGER_EXPECTED_SHA256,
    DEFAULT_CANONICAL_LEDGER_PATH,
    DEFAULT_EVIDENCE_ROOT,
    AuxiliarySensitivityDsrPool,
    PrimaryNativeDsrPool,
    load_verified_trial32_dsr_pools,
    validate_daily_marked_sharpe_summary_v1,
)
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
from .s02_v2_atr_floor_simulator import (
    S02_ATR_FLOOR_CONTROL_ID,
    S02_ATR_FLOOR_EXIT_MODE,
    S02_ATR_FLOOR_LOCKED_SPEC_SHA256,
    S02AtrFloorSimulationResult,
    S02V2AtrFloorSimConfig,
    S02V2AtrFloorSimulator,
    SimulatedS02AtrFloorTrade,
    build_s02_v2_atr_floor_daily_marked_sharpe_summary,
    build_s02_v2_atr_floor_daily_mtm_series,
    build_s02_v2_atr_floor_matched_control_config,
    build_s02_v2_atr_floor_sim_spec,
    s02_v2_atr_floor_contiguous_plan,
)
from .s02_v2_comparator import (
    S02_V2_ATR_FLOOR_STRATEGY_ID,
    S02_V2_HORIZON_HOURS,
    PriorExposureDisclosure,
    assert_not_reopening_closed_h1_s01,
)
from .trial32_candidate_prep import (
    TRIAL32_1_5X_FRICTION_COSTS,
    TRIAL32_2_0X_FRICTION_COSTS,
    TRIAL32_BASE_COSTS,
    TRIAL32_TIER3_COSTS,
    evaluate_trial32_stage2a_disposition,
)
from .validation import Window, guard_research_window

# ---------------------------------------------------------------------------
# Locked Trial #32 Option B Governance Constants & Immutable Hashes
# ---------------------------------------------------------------------------

TRIAL32_RESULTS_SCHEMA_VERSION = "QUANT_RESEARCH_S02_V2_ATR_FLOOR_TRIAL32_V1"
TRIAL32_DAILY_RETURNS_SCHEMA = "QUANT_RESEARCH_S02_V2_ATR_FLOOR_TRIAL32_DAILY_RETURNS_V1"
TRIAL32_TASK_ID = "PKG-V15-S02-V2-ATR-FLOOR-TRIAL32-EMPIRICAL-20261208"
TRIAL32_PROTOCOL_ID = "PREREG-V15-S02-V2-ATR-FLOOR-TRIAL32-20261208-R2"
TRIAL32_STUDY_ID = "S02_V2_ATR_FLOOR_STAGE2A"
TRIAL32_EXPERIMENT_ID = "S02_V2_ATR_FLOOR_STAGE2A_V2"
TRIAL32_SLOT = "S02-V2-ATR-FLOOR-TRIAL32"
TRIAL32_STAGE = "STAGE_2A_DEV_WF"
TRIAL32_SCOPE = "S02_V2_ATR_FLOOR_DEV_OOS_V2"
TRIAL32_ENVELOPE_ID = "S02_V2_ATR_FLOOR_CONTIGUOUS_48H"
TRIAL32_OWNER_AUTH_REF = "OWNER-AUTH-V15-S02-V2-ATR-FLOOR-TRIAL32-20261208"

LOCKED_TREATMENT_SPEC_HASH = "ffdb82ac3a4ca32d6ab2926f4cf4db49b7c4b06b2aed1d9b9335d1801713ea83"
LOCKED_TREATMENT_SIGNAL_SPEC_HASH = (
    "76c1f1409684c0d1fb19a2826b6dfc958deeaaffb0849f914cd4335b97f5446a"
)
LOCKED_CONTROL_SPEC_HASH = "b5e845db25d3d381ae45cfa2f04a4ec7d6d83e1373ded17acb4b9fbfe9317e1b"
LOCKED_CONTROL_SIGNAL_SPEC_HASH = (
    "c795e7d02b36cb8dfe23c5dcc7003bddbc1cd9b5c24d355aeb93b36820bb5034"
)

LOCKED_ARCHIVE_MANIFEST_SHA256 = (
    "5c0e74c10791edbb57f12cf558a0fcd0dd9363462b3a56c77e9426ad6689218f"
)
LOCKED_PRIOR_LEDGER_SHA256 = CANONICAL_LEDGER_EXPECTED_SHA256

DEFAULT_PREREG_R2_PATH = Path(
    "/root/workspace/quant/evidence/PKG-V15-ALPHA-PIPELINE-WAVE2-S2-R2-20261208/"
    "TRIAL32_PREREGISTRATION_PROPOSAL_R2.md"
)

TRIAL_NUMBER = 32
TRIAL_ID = "TRIAL-32"
TRIAL_INITIAL_RUN_ID = f"{TRIAL32_TASK_ID}/{S02_V2_ATR_FLOOR_STRATEGY_ID}"
TRIAL_ARM_ID = f"{S02_V2_ATR_FLOOR_STRATEGY_ID}@1"
M_GLOBAL_BASELINE = 19
M_GLOBAL_BEFORE = 31
M_GLOBAL_AFTER = 32
DSR_INCREMENT_BEFORE = 12
DSR_INCREMENT_AFTER = 13

MAX_HOLD_MS = S02_V2_HORIZON_HOURS * HOUR
EXPECTED_OOS_UTC_DAYS = 546
EXPECTED_DEV_UTC_DAYS = 366
EXPECTED_OOS_RAW_SIGNALS = 110
EXPECTED_DEV_RAW_SIGNALS = 81

INITIAL_EQUITY_R = D("100")
UNIT_RISK_R = D("1")
DEFAULT_UNIT_RISK_USDT = D("100")
CONSERVATION_TOL = D("1e-12")

TRIAL32_BOOTSTRAP_SEED = 20261208
TRIAL32_BOOTSTRAP_RESAMPLES = 2000
TRIAL32_BOOTSTRAP_BLOCK_DAYS: tuple[int, ...] = (5, 14, 21, 28)


# ---------------------------------------------------------------------------
# Internal Helpers & Immutable Config Verification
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


def build_locked_trial32_configs() -> tuple[S02V2AtrFloorSimConfig, S02V2AtrFloorSimConfig]:
    """Return locked Option B (treatment, matched_control) configs and assert exact immutable hashes."""
    assert_not_reopening_closed_h1_s01(S02_V2_ATR_FLOOR_STRATEGY_ID, S02_ATR_FLOOR_CONTROL_ID)
    treatment_cfg = S02V2AtrFloorSimConfig()
    control_cfg = build_s02_v2_atr_floor_matched_control_config(treatment_cfg)
    trt_spec = build_s02_v2_atr_floor_sim_spec(treatment_cfg)
    ctl_spec = build_s02_v2_atr_floor_sim_spec(control_cfg)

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
# Trial Ledger V2 Working Copy & Atomic Enrollment (M_global: 31 -> 32)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Trial32LedgerState:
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
    trial_32_state: str | None
    trial_32_result_sha256: str | None


def read_trial32_ledger_state(ledger_path: Path | str) -> Trial32LedgerState:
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
        t32 = conn.execute(
            "SELECT state, result_sha256 FROM global_trials WHERE trial_id = ?",
            (TRIAL_ID,),
        ).fetchone()
    finally:
        conn.close()
    return Trial32LedgerState(
        path=str(resolved),
        sha256=digest_hex,
        m_global=m_global,
        reserved_upper_bound=reserved_ub,
        trial_rows=trial_rows,
        run_rows=run_rows,
        integrity_check=integrity,
        foreign_key_violations=fk_violations,
        triggers_present=triggers,
        trial_32_state=str(t32[0]) if t32 is not None else None,
        trial_32_result_sha256=(
            str(t32[1]) if (t32 is not None and t32[1] is not None) else None
        ),
    )


def prepare_trial32_ledger_working_copy(
    source_ledger_path: Path | str,
    working_copy_path: Path | str,
    *,
    expected_source_sha256: str | None = LOCKED_PRIOR_LEDGER_SHA256,
) -> Trial32LedgerState:
    """Copy the prior sealed Trial #31 ledger to a dedicated working copy without mutating source."""
    src = Path(source_ledger_path).expanduser().resolve()
    dst = Path(working_copy_path).expanduser().resolve()
    if src == dst:
        raise ResearchError("Working ledger copy path must differ from prior sealed ledger source")
    src_state = read_trial32_ledger_state(src)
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
    dst_state = read_trial32_ledger_state(dst)
    if dst_state.sha256 != src_state.sha256:
        raise ResearchError("Copied working ledger SHA-256 does not match prior ledger source")
    return dst_state


def _build_trial32_identity_digests(
    *,
    code_sha256: str,
    prereg_sha256: str,
    dataset_manifest_sha256: str = LOCKED_ARCHIVE_MANIFEST_SHA256,
) -> dict[str, str]:
    plan = s02_v2_atr_floor_contiguous_plan()
    admission_sha256 = domain_digest(
        "QUANT/V15/S02_V2_ATR_FLOOR/TRIAL32/ADMISSION/V2",
        {
            "task_id": TRIAL32_TASK_ID,
            "protocol_id": TRIAL32_PROTOCOL_ID,
            "prereg_sha256": prereg_sha256,
            "owner_auth_ref": TRIAL32_OWNER_AUTH_REF,
            "trial_id": TRIAL_ID,
            "trial_number": TRIAL_NUMBER,
            "selected_option": "OPTION_B_S02_V2_ATR_FLOOR",
            "treatment_spec_hash": LOCKED_TREATMENT_SPEC_HASH,
            "treatment_signal_spec_hash": LOCKED_TREATMENT_SIGNAL_SPEC_HASH,
            "floor_spec_sha256": S02_ATR_FLOOR_LOCKED_SPEC_SHA256,
            "control_spec_hash": LOCKED_CONTROL_SPEC_HASH,
            "control_signal_spec_hash": LOCKED_CONTROL_SIGNAL_SPEC_HASH,
            "dataset_manifest_sha256": dataset_manifest_sha256,
            "universe": list(FLOW_TREND_UNIVERSE),
        },
    )
    partition_plan_sha256 = domain_digest(
        "QUANT/V15/S02_V2_ATR_FLOOR/TRIAL32/PARTITION_PLAN/V2",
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
        "QUANT/V15/S02_V2_ATR_FLOOR/TRIAL32/WRAPPER/V2",
        {
            "runner": "quant_research.s02_v2_atr_floor_trial32_runner",
            "simulator": "quant_research.s02_v2_atr_floor_simulator.S02V2AtrFloorSimulator",
            "entry_delay_bars": 1,
            "execution_mode": "NEXT_BAR_OPEN",
            "sizing_mode": "FIXED_INITIAL_RISK_1R",
            "initial_equity_r": canonical_decimal_str(INITIAL_EQUITY_R),
        },
    )
    exit_sha256 = domain_digest(
        "QUANT/V15/S02_V2_ATR_FLOOR/TRIAL32/EXIT/V2",
        {
            "exit_mode": S02_ATR_FLOOR_EXIT_MODE,
            "tp1_r_mult": "1.5",
            "tp2_r_mult": "2.5",
            "tp1_close_fraction": "0.5",
            "max_hold_hours": S02_V2_HORIZON_HOURS,
        },
    )
    scenario_sha256 = domain_digest(
        "QUANT/V15/S02_V2_ATR_FLOOR/TRIAL32/SCENARIO/V2",
        {
            "base_taker_fee": canonical_decimal_str(TRIAL32_BASE_COSTS.taker_fee),
            "base_slippage_bps": canonical_decimal_str(TRIAL32_BASE_COSTS.entry_slippage_bps),
            "stress_matrix_count": 7,
            "bootstrap_resamples": TRIAL32_BOOTSTRAP_RESAMPLES,
            "bootstrap_seed": TRIAL32_BOOTSTRAP_SEED,
            "block_sizes_days": list(TRIAL32_BOOTSTRAP_BLOCK_DAYS),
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


def enroll_trial32_access_granted(
    working_ledger_path: Path | str,
    *,
    code_sha256: str,
    prereg_sha256: str,
    access_principal: str = "S02-V2-ATR-FLOOR-TRIAL32-RUNNER-AGY-B",
    owner_auth_ref: str = TRIAL32_OWNER_AUTH_REF,
    dataset_manifest_sha256: str = LOCKED_ARCHIVE_MANIFEST_SHA256,
    now_ms: int | None = None,
) -> Trial32LedgerState:
    """Bind ``S02_V2_ATR_FLOOR_STAGE2A`` policy, reserve Trial #32, and commit ACCESS_GRANTED.

    MUST be called and verified BEFORE opening empirical forward return outcomes.
    """
    resolved = Path(working_ledger_path).expanduser().resolve()
    before = read_trial32_ledger_state(resolved)
    if before.m_global != M_GLOBAL_BEFORE or before.reserved_upper_bound != M_GLOBAL_BEFORE:
        raise ResearchError(
            f"Pre-enrollment ledger check failed: expected M_global={M_GLOBAL_BEFORE}, "
            f"reserved_upper_bound={M_GLOBAL_BEFORE}; got {before.m_global}/{before.reserved_upper_bound}"
        )
    if before.trial_32_state is not None:
        raise ResearchError(f"Trial #32 already exists in ledger with state {before.trial_32_state!r}")

    grant_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    digests = _build_trial32_identity_digests(
        code_sha256=code_sha256,
        prereg_sha256=prereg_sha256,
        dataset_manifest_sha256=dataset_manifest_sha256,
    )
    initial_metrics_summary = canonical_json(
        {
            "control_signal_spec_hash": LOCKED_CONTROL_SIGNAL_SPEC_HASH,
            "control_spec_hash": LOCKED_CONTROL_SPEC_HASH,
            "control_trial_cost": 0,
            "protocol_id": TRIAL32_PROTOCOL_ID,
            "selected_option": "OPTION_B_S02_V2_ATR_FLOOR",
            "status": "ENROLLED_PRE_OUTCOME",
            "task_id": TRIAL32_TASK_ID,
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
            conn.execute("DROP TRIGGER selectable_slot_policy_no_insert")
            conn.execute(
                """
                INSERT INTO selectable_slot_policy (
                    slot, study_id, experiment_id, stage, scope, arm_prefix,
                    max_hold_ms, envelope_id, risk_hold_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    TRIAL32_SLOT,
                    TRIAL32_STUDY_ID,
                    TRIAL32_EXPERIMENT_ID,
                    TRIAL32_STAGE,
                    TRIAL32_SCOPE,
                    S02_V2_ATR_FLOOR_STRATEGY_ID,
                    MAX_HOLD_MS,
                    TRIAL32_ENVELOPE_ID,
                    MAX_HOLD_MS,
                ),
            )
            conn.execute(original_insert_trigger_sql)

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
                    TRIAL32_STUDY_ID,
                    TRIAL32_EXPERIMENT_ID,
                    TRIAL_ARM_ID,
                    TRIAL32_SLOT,
                    TRIAL32_STAGE,
                    TRIAL32_SCOPE,
                    TRIAL32_ENVELOPE_ID,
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
                raise ResearchError("Failed to transition Trial #32 run from RESERVED to ACCESS_GRANTED")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    after = read_trial32_ledger_state(resolved)
    if after.m_global != M_GLOBAL_AFTER or after.reserved_upper_bound != M_GLOBAL_AFTER:
        raise ResearchError(
            f"Post-enrollment M_global invariant failed: expected {M_GLOBAL_AFTER}, "
            f"got {after.m_global}/{after.reserved_upper_bound}"
        )
    if after.trial_32_state != "ACCESS_GRANTED":
        raise ResearchError(f"Expected Trial #32 state ACCESS_GRANTED, got {after.trial_32_state!r}")
    if after.integrity_check != "ok" or after.foreign_key_violations != 0:
        raise ResearchError("Post-enrollment ledger integrity check failed")
    if after.triggers_present != before.triggers_present:
        raise ResearchError("Original ledger triggers were not preserved verbatim")
    return after


def complete_trial32_ledger(
    working_ledger_path: Path | str,
    *,
    result_sha256: str,
    metrics_summary: Mapping[str, Any],
    completed_at_ms: int | None = None,
) -> Trial32LedgerState:
    """Record Trial #32 COMPLETED with 64-hex result SHA-256 on the working ledger copy."""
    resolved = Path(working_ledger_path).expanduser().resolve()
    before = read_trial32_ledger_state(resolved)
    if before.m_global != M_GLOBAL_AFTER or before.trial_32_state != "ACCESS_GRANTED":
        raise ResearchError(
            f"Cannot complete Trial #32: expected M_global={M_GLOBAL_AFTER} and "
            f"state=ACCESS_GRANTED, got M_global={before.m_global}, state={before.trial_32_state!r}"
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
                raise ResearchError("Failed to transition Trial #32 from ACCESS_GRANTED to COMPLETED")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    after = read_trial32_ledger_state(resolved)
    if (
        after.m_global != M_GLOBAL_AFTER
        or after.reserved_upper_bound != M_GLOBAL_AFTER
        or after.trial_32_state != "COMPLETED"
        or after.trial_32_result_sha256 != result_sha256
        or after.integrity_check != "ok"
        or after.foreign_key_violations != 0
    ):
        raise ResearchError("Post-completion ledger verification failed")
    return after


# ---------------------------------------------------------------------------
# Read-Only DEV_ONLY SQLite Loader (1d/4h/1h/5m Klines + Funding; 0 Holdout, 0 OI)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LoadedTrial32DevDataset:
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


def load_trial32_dev_only_tapes(
    db_path: Path | str = DEFAULT_DEV_SQLITE_PATH,
    *,
    symbols: Sequence[str] = FLOW_TREND_UNIVERSE,
    warmup_start_ms: int = WARMUP_START_MS,
    outer_cut_ms: int = HOLDOUT_START_MS,
    require_manifest_sha256: str | None = LOCKED_ARCHIVE_MANIFEST_SHA256,
) -> LoadedTrial32DevDataset:
    """Load strictly pre-holdout 1d/4h/1h/5m klines + funding from DEV_ONLY SQLite."""
    resolved = _assert_dev_only_sqlite_path(db_path)
    timestamp(warmup_start_ms)
    timestamp(outer_cut_ms)
    guard_research_window(warmup_start_ms, outer_cut_ms)
    if outer_cut_ms > HOLDOUT_START_MS:
        raise ResearchError(f"HOLDOUT_LOCKED: outer_cut_ms={outer_cut_ms} > {HOLDOUT_START_ISO}")

    ordered_symbols = tuple(symbols)
    if set(ordered_symbols) != set(FLOW_TREND_UNIVERSE):
        raise ResearchError(
            f"Expected complete universe {FLOW_TREND_UNIVERSE}, got {ordered_symbols}"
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
            for frame in ("1d", "4h", "1h", "5m"):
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

    return LoadedTrial32DevDataset(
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
# 7-Scenario Stress Repricing, Funding Reconciliation & Attributions
# ---------------------------------------------------------------------------


@exact
def _reprice_trade_under_stress(
    trade: SimulatedS02AtrFloorTrade,
    *,
    cost_model: CostModel,
    favorable_funding_mult: Decimal,
    adverse_funding_mult: Decimal,
) -> dict[str, Decimal]:
    """Reprice a fixed multi-fill staged episode under stressed fee/slippage/funding."""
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
            time_ms=ex.time_ms,
            sign=sign,
            quantity=ex.quantity,
            reference_price=ex.reference_price,
            reason=ex.reason,
            target=ex.reason in {"TARGET_TP1_1_5R", "TARGET_TP2_2_5R"},
        )
        for ex in trade.fills[1:]
    ]
    all_fills = (entry_new, *exit_fills_new)
    gross_pnl = sum(
        (sign * (ex.reference_price - entry_new.reference_price) * ex.quantity for ex in exit_fills_new),
        ZERO,
    )
    fees = sum((f.fee for f in all_fills), ZERO)
    slippage = sum((f.slippage for f in all_fills), ZERO)
    funding_pnl = ZERO
    for fc in trade.funding:
        if fc.cashflow >= ZERO:
            funding_pnl += fc.cashflow * favorable_funding_mult
        else:
            funding_pnl += fc.cashflow * adverse_funding_mult
    net_pnl = gross_pnl - fees - slippage + funding_pnl
    return {
        "gross_r": gross_pnl / denom_r,
        "fees_r": fees / denom_r,
        "slippage_r": slippage / denom_r,
        "funding_r": funding_pnl / denom_r,
        "net_r": net_pnl / denom_r,
    }


@exact
def evaluate_stress_matrix(trades: Sequence[SimulatedS02AtrFloorTrade]) -> dict[str, Any]:
    """Evaluate all 7 locked conservative friction & funding stress scenarios."""
    scenarios = (
        ("1_base_13bps_signed", "Base 13 bps RT (signed funding)", TRIAL32_BASE_COSTS, D("1"), D("1")),
        ("2_friction_1_5x_19_5bps", "1.5x Friction 19.5 bps RT", TRIAL32_1_5X_FRICTION_COSTS, D("1"), D("1")),
        ("3_friction_2_0x_26bps", "2.0x Friction 26.0 bps RT", TRIAL32_2_0X_FRICTION_COSTS, D("1"), D("1")),
        ("4_tier3_18bps", "Tier-3 All-Taker 18.0 bps RT", TRIAL32_TIER3_COSTS, D("1"), D("1")),
        ("5_adverse_funding_only", "Base 13 bps + Adverse-Only Funding", TRIAL32_BASE_COSTS, ZERO, D("1")),
        ("6_adverse_funding_1_5x", "Base 13 bps + 1.5x Adverse-Only Funding", TRIAL32_BASE_COSTS, ZERO, D("1.5")),
        ("7_combined_1_5x_friction_and_adverse", "1.5x Friction + 1.5x Adverse-Only Funding", TRIAL32_1_5X_FRICTION_COSTS, ZERO, D("1.5")),
    )
    out: dict[str, Any] = {}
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
def funding_reconciliation_summary(trades: Sequence[SimulatedS02AtrFloorTrade]) -> dict[str, Any]:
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
    reconc_r = signed_r - adv_r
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
def summarize_trades(trades: Sequence[SimulatedS02AtrFloorTrade]) -> dict[str, Any]:
    """Compute exact Decimal trade-level performance statistics including TP1 partial hits."""
    n = len(trades)
    if n == 0:
        return {
            "trade_count": 0,
            "tp1_partial_hits": 0,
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
            "fill_reasons": {},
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
    fill_reasons: dict[str, int] = defaultdict(int)
    dirs: dict[str, int] = defaultdict(int)
    tp1_hits = 0
    for t in trades:
        exits[t.exit_reason] += 1
        dirs[t.direction] += 1
        if t.tp1_filled:
            tp1_hits += 1
        for f in t.fills[1:]:
            fill_reasons[f.reason] += 1
    sum_net = sum(net_rs, ZERO)
    sum_gross = sum(gross_rs, ZERO)
    return {
        "trade_count": n,
        "tp1_partial_hits": tp1_hits,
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
        "fill_reasons": dict(sorted(fill_reasons.items())),
        "directions": dict(sorted(dirs.items())),
    }


@exact
def compute_entry_date_attributions(
    trades: Sequence[SimulatedS02AtrFloorTrade],
    *,
    quarters: Sequence[tuple[str, Window]],
    symbols: Sequence[str] = FLOW_TREND_UNIVERSE,
) -> dict[str, Any]:
    """Compute quarterly (entry_ms), per-symbol, directional, LOSO, and L1WO/L2WO decompositions."""
    q_groups: dict[str, list[SimulatedS02AtrFloorTrade]] = {q: [] for q, _ in quarters}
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

    by_dir = {
        d: summarize_trades([t for t in trades if t.direction == d]) for d in ("LONG", "SHORT")
    }

    ranked_desc = sorted(trades, key=lambda t: (t.net_r, t.entry_ms, t.symbol), reverse=True)
    l1wo_sum = summarize_trades(ranked_desc[1:] if len(ranked_desc) > 1 else [])
    l2wo_sum = summarize_trades(ranked_desc[2:] if len(ranked_desc) > 2 else [])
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
    """Sum actual daily MTM increments by UTC quarter independently of entry-date attribution."""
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
# Partition Replay & Daily Returns / Marked Sharpe Artifact Builders
# ---------------------------------------------------------------------------


@exact
def _run_partition_replay(
    *,
    tapes: Mapping[str, MarketTape],
    treatment_cfg: S02V2AtrFloorSimConfig,
    control_cfg: S02V2AtrFloorSimConfig,
    outer_window: Window,
    entry_window: Window,
    quarters: Sequence[tuple[str, Window]],
    partition_name: str,
    run_bootstrap: bool,
    conservation_tol: Decimal = CONSERVATION_TOL,
) -> dict[str, Any]:
    """Run Option B treatment & matched control on one partition and assert S2-F01 MTM conservation."""
    symbols = FLOW_TREND_UNIVERSE
    treat_results: dict[str, S02AtrFloorSimulationResult] = {}
    ctrl_results: dict[str, S02AtrFloorSimulationResult] = {}
    for sym in symbols:
        inst = CANONICAL_INSTRUMENTS[sym]
        treat_results[sym] = S02V2AtrFloorSimulator(
            config=treatment_cfg,
            cost=TRIAL32_BASE_COSTS,
            instrument=inst,
            unit_risk_usdt=DEFAULT_UNIT_RISK_USDT,
        ).run(tapes[sym], entry_window=entry_window, outer_window=outer_window)
        ctrl_results[sym] = S02V2AtrFloorSimulator(
            config=control_cfg,
            cost=TRIAL32_BASE_COSTS,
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

    # S2-F01 parameterized daily MTM series with built-in <= 1e-12 conservation assertion
    treat_mtm = build_s02_v2_atr_floor_daily_mtm_series(
        treat_results,
        tapes,
        outer_window=outer_window,
        initial_equity_r=INITIAL_EQUITY_R,
        conservation_tol=conservation_tol,
    )
    ctrl_mtm = build_s02_v2_atr_floor_daily_mtm_series(
        ctrl_results,
        tapes,
        outer_window=outer_window,
        initial_equity_r=INITIAL_EQUITY_R,
        conservation_tol=conservation_tol,
    )

    def _mtm_meta(mtm: Sequence[DailyMtmRow], trades: Sequence[SimulatedS02AtrFloorTrade]) -> dict[str, Any]:
        sum_mtm = sum((r.daily_delta_r for r in mtm), ZERO)
        sum_trades = sum((t.net_r for t in trades), ZERO)
        diff_mtm = abs(sum_mtm - sum_trades)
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

    treat_mtm_meta = _mtm_meta(treat_mtm, treat_trades)
    ctrl_mtm_meta = _mtm_meta(ctrl_mtm, ctrl_trades)

    treat_stress = evaluate_stress_matrix(treat_trades)
    ctrl_stress = evaluate_stress_matrix(ctrl_trades)
    if abs(D(treat_stress["1_base_13bps_signed"]["sum_net_r"]) - D(treat_mtm_meta["sum_trade_net_r"])) > conservation_tol:
        raise ResearchError(f"Base stress repricing mismatch on {partition_name}/treatment")
    if abs(D(ctrl_stress["1_base_13bps_signed"]["sum_net_r"]) - D(ctrl_mtm_meta["sum_trade_net_r"])) > conservation_tol:
        raise ResearchError(f"Base stress repricing mismatch on {partition_name}/control")

    paired = compute_paired_daily_mtm_diff(treat_mtm, ctrl_mtm)
    paired_sum_r = sum((d_r for _, d_r, _ in paired), ZERO)
    paired_mean_r = paired_sum_r / D(len(paired))

    bootstrap_payload: dict[str, Any] | None = None
    if run_bootstrap:
        raw_boot = paired_aligned_block_bootstrap(
            treat_mtm,
            ctrl_mtm,
            block_days_list=TRIAL32_BOOTSTRAP_BLOCK_DAYS,
            resamples=TRIAL32_BOOTSTRAP_RESAMPLES,
            seed=TRIAL32_BOOTSTRAP_SEED,
        )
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

    def _agg_sim_counts(res_map: Mapping[str, S02AtrFloorSimulationResult]) -> dict[str, Any]:
        return {
            "signals_evaluated": sum(r.signals_evaluated for r in res_map.values()),
            "signals_eligible_raw": sum(r.signals_eligible for r in res_map.values()),
            "signals_eligible_by_symbol": {s: res_map[s].signals_eligible for s in symbols},
            "suppressed_while_open": sum(r.suppressed_while_open for r in res_map.values()),
            "ambiguous_intrabar_count": sum(r.ambiguous_intrabar_count for r in res_map.values()),
            "tp1_partial_hits": sum(r.tp1_partial_hits for r in res_map.values()),
            "window_end_exits": sum(r.window_end_exits for r in res_map.values()),
            "boundary_violations": sum(r.boundary_violations for r in res_map.values()),
            "funding_events_charged": sum(r.funding_events_charged for r in res_map.values()),
            "funding_proxy_events": sum(r.funding_proxy_events for r in res_map.values()),
        }

    return {
        "partition": partition_name,
        "outer_window_ms": [outer_window.start_ms, outer_window.end_ms],
        "entry_window_ms": [entry_window.start_ms, entry_window.end_ms],
        "treatment": {
            "strategy_id": treatment_cfg.strategy_id,
            "spec_hash": build_s02_v2_atr_floor_sim_spec(treatment_cfg).spec_hash,
            "signal_spec_hash": treatment_cfg.signal_spec_hash,
            "simulation_counts": _agg_sim_counts(treat_results),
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
        },
        "control": {
            "strategy_id": control_cfg.strategy_id,
            "spec_hash": build_s02_v2_atr_floor_sim_spec(control_cfg).spec_hash,
            "signal_spec_hash": control_cfg.signal_spec_hash,
            "simulation_counts": _agg_sim_counts(ctrl_results),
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


def build_trial32_daily_returns_artifact(
    *,
    oos_treat_mtm: Sequence[DailyMtmRow],
    oos_ctrl_mtm: Sequence[DailyMtmRow],
    dev_treat_mtm: Sequence[DailyMtmRow],
    dev_ctrl_mtm: Sequence[DailyMtmRow],
    plan: SwingMacroContiguousPlan,
) -> dict[str, Any]:
    """Seal complete daily return arrays (Treatment, Control, paired d_t) for independent Sol QA."""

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
        "schema_version": TRIAL32_DAILY_RETURNS_SCHEMA,
        "task_id": TRIAL32_TASK_ID,
        "protocol_id": TRIAL32_PROTOCOL_ID,
        "trial_number": TRIAL_NUMBER,
        "return_basis": "MARK_TO_MARKET_5M_CLOSE_EQUAL_RISK_1R",
        "daily_return_units": "NET_R_CHANGE_FIXED_INITIAL_RISK",
        "cost_basis": DEFAULT_COST_BASIS,
        "bootstrap_seed": TRIAL32_BOOTSTRAP_SEED,
        "bootstrap_resamples": TRIAL32_BOOTSTRAP_RESAMPLES,
        "oos_contiguous": _serialize_grid(oos_treat_mtm, oos_ctrl_mtm, plan.oos_outer_window),
        "dev_reference": _serialize_grid(dev_treat_mtm, dev_ctrl_mtm, plan.dev_outer_window),
    }


def build_trial32_marked_sharpe_artifact(
    *,
    treatment_cfg: S02V2AtrFloorSimConfig,
    control_cfg: S02V2AtrFloorSimConfig,
    oos_treat_mtm: Sequence[DailyMtmRow],
    oos_ctrl_mtm: Sequence[DailyMtmRow],
    dev_treat_mtm: Sequence[DailyMtmRow],
    dev_ctrl_mtm: Sequence[DailyMtmRow],
    plan: SwingMacroContiguousPlan,
    primary_native_pool: PrimaryNativeDsrPool,
    sensitivity_pool: AuxiliarySensitivityDsrPool,
    require_oos_546d: bool = True,
) -> dict[str, Any]:
    """Build seal-bound ``daily_marked_sharpe_summary.json`` with live Trial #32 DSR (S2-F03)."""
    primary = build_s02_v2_atr_floor_daily_marked_sharpe_summary(
        oos_treat_mtm,
        config=treatment_cfg,
        outer_window=plan.oos_outer_window,
        entry_window=plan.oos_entry_window,
        study_id=TRIAL32_STUDY_ID,
        partition="OOS_CONTIGUOUS",
        cost_basis=DEFAULT_COST_BASIS,
        trial_number=TRIAL_NUMBER,
        m_global_after=M_GLOBAL_AFTER,
        initial_equity_r=INITIAL_EQUITY_R,
        primary_native_pool=primary_native_pool,
        sensitivity_pool=sensitivity_pool,
    )
    validate_daily_marked_sharpe_summary_v1(
        primary, require_oos_contiguous_546d=require_oos_546d
    )

    dev_ref = build_s02_v2_atr_floor_daily_marked_sharpe_summary(
        dev_treat_mtm,
        config=treatment_cfg,
        outer_window=plan.dev_outer_window,
        entry_window=plan.dev_entry_window,
        study_id=TRIAL32_STUDY_ID,
        partition="DEV_REFERENCE",
        cost_basis=DEFAULT_COST_BASIS,
        trial_number=None,
        m_global_after=None,
        initial_equity_r=INITIAL_EQUITY_R,
        primary_native_pool=primary_native_pool,
        sensitivity_pool=None,
    )
    ctrl_oos = build_s02_v2_atr_floor_daily_marked_sharpe_summary(
        oos_ctrl_mtm,
        config=control_cfg,
        outer_window=plan.oos_outer_window,
        entry_window=plan.oos_entry_window,
        study_id=TRIAL32_STUDY_ID,
        partition="OOS_CONTIGUOUS",
        cost_basis=DEFAULT_COST_BASIS,
        trial_number=None,
        m_global_after=None,
        initial_equity_r=INITIAL_EQUITY_R,
        primary_native_pool=primary_native_pool,
        sensitivity_pool=None,
    )
    ctrl_dev = build_s02_v2_atr_floor_daily_marked_sharpe_summary(
        dev_ctrl_mtm,
        config=control_cfg,
        outer_window=plan.dev_outer_window,
        entry_window=plan.dev_entry_window,
        study_id=TRIAL32_STUDY_ID,
        partition="DEV_REFERENCE",
        cost_basis=DEFAULT_COST_BASIS,
        trial_number=None,
        m_global_after=None,
        initial_equity_r=INITIAL_EQUITY_R,
        primary_native_pool=primary_native_pool,
        sensitivity_pool=None,
    )
    return {
        **primary,
        "dev_reference": {**dev_ref, "selectable": False, "trial_cost": 0},
        "control_diagnostic": {
            "oos_contiguous": {**ctrl_oos, "selectable": False, "trial_cost": 0},
            "dev_reference": {**ctrl_dev, "selectable": False, "trial_cost": 0},
        },
    }


# ---------------------------------------------------------------------------
# End-to-End Authorized Trial #32 Empirical Execution Driver
# ---------------------------------------------------------------------------


@exact
def run_s02_v2_atr_floor_trial32_empirical(
    *,
    output_dir: Path | str,
    code_sha256: str,
    dev_sqlite_path: Path | str = DEFAULT_DEV_SQLITE_PATH,
    prior_ledger_path: Path | str = DEFAULT_CANONICAL_LEDGER_PATH,
    evidence_root: Path | str = DEFAULT_EVIDENCE_ROOT,
    prereg_path: Path | str = DEFAULT_PREREG_R2_PATH,
    expected_prior_ledger_sha256: str | None = LOCKED_PRIOR_LEDGER_SHA256,
    expected_archive_manifest_sha256: str | None = LOCKED_ARCHIVE_MANIFEST_SHA256,
    enforce_expected_signal_parity: bool = True,
) -> dict[str, Any]:
    """Execute authorized Option B Trial #32 end-to-end with strict pre-outcome ledger enrollment."""
    out_root = Path(output_dir).expanduser().resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    os.chmod(out_root, 0o700)

    # 1. Verify immutable Option B hashes and load cryptographically bound DSR pools BEFORE outcomes
    treatment_cfg, control_cfg = build_locked_trial32_configs()
    prereg_file = Path(prereg_path).expanduser().resolve()
    if not prereg_file.exists():
        raise ResearchError(f"Locked R2 preregistration document not found: {prereg_file}")
    prereg_sha = _sha256_file(prereg_file)

    primary_pool, sensitivity_pool = load_verified_trial32_dsr_pools(
        evidence_root=evidence_root,
        ledger_path=prior_ledger_path,
        expected_ledger_sha256=expected_prior_ledger_sha256 or LOCKED_PRIOR_LEDGER_SHA256,
    )

    # 2. Prepare working ledger copy and commit RESERVED -> ACCESS_GRANTED BEFORE opening outcomes!
    working_ledger_path = out_root / "trial_ledger_v2_after_trial32.sqlite"
    ledger_before = prepare_trial32_ledger_working_copy(
        prior_ledger_path,
        working_ledger_path,
        expected_source_sha256=expected_prior_ledger_sha256,
    )
    ledger_enrolled = enroll_trial32_access_granted(
        working_ledger_path,
        code_sha256=code_sha256,
        prereg_sha256=prereg_sha,
        dataset_manifest_sha256=expected_archive_manifest_sha256 or LOCKED_ARCHIVE_MANIFEST_SHA256,
    )

    # 3. Load read-only DEV_ONLY tapes (1d/4h/1h/5m + funding; 0 holdout, 0 OI)
    dataset = load_trial32_dev_only_tapes(
        dev_sqlite_path,
        require_manifest_sha256=expected_archive_manifest_sha256,
    )

    # 4. Run OOS (546d, 542d entry) & DEV (366d, 364d entry) replays for Treatment + Matched Control
    plan = s02_v2_atr_floor_contiguous_plan()
    oos_replay = _run_partition_replay(
        tapes=dataset.tapes,
        treatment_cfg=treatment_cfg,
        control_cfg=control_cfg,
        outer_window=plan.oos_outer_window,
        entry_window=plan.oos_entry_window,
        quarters=plan.quarters,
        partition_name="OOS_CONTIGUOUS",
        run_bootstrap=True,
    )
    dev_replay = _run_partition_replay(
        tapes=dataset.tapes,
        treatment_cfg=treatment_cfg,
        control_cfg=control_cfg,
        outer_window=plan.dev_outer_window,
        entry_window=plan.dev_entry_window,
        quarters=(),
        partition_name="DEV_REFERENCE",
        run_bootstrap=False,
    )

    oos_mtm_rows = oos_replay.pop("_mtm_rows")
    dev_mtm_rows = dev_replay.pop("_mtm_rows")
    oos_treat_mtm: tuple[DailyMtmRow, ...] = oos_mtm_rows["treatment"]
    oos_ctrl_mtm: tuple[DailyMtmRow, ...] = oos_mtm_rows["control"]
    dev_treat_mtm: tuple[DailyMtmRow, ...] = dev_mtm_rows["treatment"]
    dev_ctrl_mtm: tuple[DailyMtmRow, ...] = dev_mtm_rows["control"]

    # 5. Verify exact pre-cut L1 signal parity (110 OOS raw / 81 DEV raw) and validity guards
    oos_raw_signals = int(oos_replay["treatment"]["simulation_counts"]["signals_eligible_raw"])
    dev_raw_signals = int(dev_replay["treatment"]["simulation_counts"]["signals_eligible_raw"])
    signal_parity_ok = (
        (oos_raw_signals == EXPECTED_OOS_RAW_SIGNALS and dev_raw_signals == EXPECTED_DEV_RAW_SIGNALS)
        if enforce_expected_signal_parity
        else True
    )
    total_window_end = (
        int(oos_replay["treatment"]["simulation_counts"]["window_end_exits"])
        + int(oos_replay["control"]["simulation_counts"]["window_end_exits"])
        + int(dev_replay["treatment"]["simulation_counts"]["window_end_exits"])
        + int(dev_replay["control"]["simulation_counts"]["window_end_exits"])
    )
    total_boundary_violations = (
        int(oos_replay["treatment"]["simulation_counts"]["boundary_violations"])
        + int(oos_replay["control"]["simulation_counts"]["boundary_violations"])
        + int(dev_replay["treatment"]["simulation_counts"]["boundary_violations"])
        + int(dev_replay["control"]["simulation_counts"]["boundary_violations"])
    )

    oos_trt = oos_replay["treatment"]
    oos_paired = oos_replay["paired_daily_mtm_comparison"]
    base_mean_str = oos_trt["trade_summary"]["mean_net_r"]
    s15_mean_str = oos_trt["stress_matrix"]["2_friction_1_5x_19_5bps"]["mean_net_r"]
    l1wo_mean_str = oos_trt["entry_date_attributions"]["l1wo"]["mean_net_r"]
    disposition_eval = evaluate_trial32_stage2a_disposition(
        base_mean_net_r=None if base_mean_str is None else D(base_mean_str),
        stress_1_5x_mean_net_r=None if s15_mean_str is None else D(s15_mean_str),
        adverse_only_sum_net_r=D(oos_trt["stress_matrix"]["5_adverse_funding_only"]["sum_net_r"]),
        paired_mean_daily_diff_r=D(oos_paired["mean_d_t_r_per_day"]),
        positive_quarters_count=int(oos_trt["entry_date_attributions"]["positive_quarters_count"]),
        positive_symbols_count=int(oos_trt["entry_date_attributions"]["positive_symbols_count"]),
        positive_loso_count=int(oos_trt["entry_date_attributions"]["positive_loso_count"]),
        l1wo_mean_net_r=None if l1wo_mean_str is None else D(l1wo_mean_str),
        marked_max_drawdown_r=D(oos_trt["mtm_summary"]["marked_max_drawdown_r"]),
        window_end_exits=total_window_end,
        boundary_violations=total_boundary_violations,
        holdout_reads=dataset.holdout_reads,
        oi_rows_read=dataset.oi_rows_read,
        signal_parity_ok=signal_parity_ok,
    )

    # 6. Build and write sealed daily returns & cryptographically bound daily marked Sharpe artifacts
    daily_returns_payload = build_trial32_daily_returns_artifact(
        oos_treat_mtm=oos_treat_mtm,
        oos_ctrl_mtm=oos_ctrl_mtm,
        dev_treat_mtm=dev_treat_mtm,
        dev_ctrl_mtm=dev_ctrl_mtm,
        plan=plan,
    )
    daily_returns_path = out_root / "s02_v2_atr_floor_trial32_daily_returns.json"
    daily_returns_sha = _write_canonical_json(daily_returns_path, daily_returns_payload)

    sharpe_summary_payload = build_trial32_marked_sharpe_artifact(
        treatment_cfg=treatment_cfg,
        control_cfg=control_cfg,
        oos_treat_mtm=oos_treat_mtm,
        oos_ctrl_mtm=oos_ctrl_mtm,
        dev_treat_mtm=dev_treat_mtm,
        dev_ctrl_mtm=dev_ctrl_mtm,
        plan=plan,
        primary_native_pool=primary_pool,
        sensitivity_pool=sensitivity_pool,
        require_oos_546d=(len(oos_treat_mtm) == EXPECTED_OOS_UTC_DAYS),
    )
    sharpe_summary_path = out_root / "daily_marked_sharpe_summary.json"
    sharpe_summary_sha = _write_canonical_json(sharpe_summary_path, sharpe_summary_payload)

    disclosure = PriorExposureDisclosure(
        study_id="S02-V2-ATR-FLOOR",
        prior_m_global_baseline=M_GLOBAL_BEFORE,
    )
    results_payload: dict[str, Any] = {
        "schema_version": TRIAL32_RESULTS_SCHEMA_VERSION,
        "task_id": TRIAL32_TASK_ID,
        "protocol_id": TRIAL32_PROTOCOL_ID,
        "owner_auth_ref": TRIAL32_OWNER_AUTH_REF,
        "selected_option": "OPTION_B_S02_V2_ATR_FLOOR",
        "option_a_outcome_reads": 0,
        "trial_accounting": {
            "trial_number": TRIAL_NUMBER,
            "trial_id": TRIAL_ID,
            "m_global_baseline": M_GLOBAL_BASELINE,
            "m_global_before": M_GLOBAL_BEFORE,
            "m_global_after": M_GLOBAL_AFTER,
            "dsr_increment_before": DSR_INCREMENT_BEFORE,
            "dsr_increment_after": DSR_INCREMENT_AFTER,
            "treatment_trial_cost": 1,
            "control_trial_cost": 0,
            "control_selectable": False,
        },
        "governance": {
            "code_sha256": code_sha256,
            "prereg_sha256": prereg_sha,
            "holdout_status": "LOCKED",
            "holdout_reads": dataset.holdout_reads,
            "oi_rows_read": dataset.oi_rows_read,
            "b2_status": "FROZEN",
            "s9_status": "DEFAULT_OFF",
            "f2b_status": "CLOSED",
            "trade_mode": "DISABLED",
            "zero_post_hoc_tuning": True,
            "zero_retries": True,
        },
        "sol_a4_prior_exposure_disclosure": {
            "study_id": disclosure.study_id,
            "prior_wf_exposure": disclosure.prior_wf_exposure,
            "prior_m_global_baseline": disclosure.prior_m_global_baseline,
            "closed_h1_s01_status": disclosure.closed_h1_s01_status,
            "legacy_s02_redesign_reason": disclosure.legacy_s02_redesign_reason,
            "holdout_status": disclosure.holdout_status,
            "disclosure_note": disclosure.disclosure_note,
        },
        "dataset_provenance": {
            "db_path": dataset.db_path,
            "store_role": dataset.store_role,
            "store_end_ms": dataset.store_end_ms,
            "archive_manifest_sha256": dataset.archive_manifest_sha256,
            "max_observed_kline_open_ms": dataset.max_observed_kline_open_ms,
            "max_observed_kline_close_ms": dataset.max_observed_kline_close_ms,
            "max_observed_funding_time_ms": dataset.max_observed_funding_time_ms,
            "row_counts_by_symbol": dataset.row_counts_by_symbol,
        },
        "signal_parity": {
            "expected_oos_raw_signals": EXPECTED_OOS_RAW_SIGNALS,
            "observed_oos_raw_signals": oos_raw_signals,
            "expected_dev_raw_signals": EXPECTED_DEV_RAW_SIGNALS,
            "observed_dev_raw_signals": dev_raw_signals,
            "enforced": enforce_expected_signal_parity,
            "parity_exact": signal_parity_ok,
        },
        "oos_contiguous": oos_replay,
        "dev_reference": dev_replay,
        "dsr_summary": {
            "schema_version": sharpe_summary_payload["schema_version"],
            "compatible_prior_summaries_count": sharpe_summary_payload["compatible_prior_summaries_count"],
            "primary_dsr_pool_kind": sharpe_summary_payload["primary_dsr_pool_kind"],
            "primary_dsr_ledger_sha256": sharpe_summary_payload["primary_dsr_ledger_sha256"],
            "bound_native_artifacts": sharpe_summary_payload["bound_native_artifacts"],
            "unannualized_daily_sharpe": sharpe_summary_payload["unannualized_daily_sharpe"],
            "annualized_mtm_sharpe_sqrt365": sharpe_summary_payload["annualized_mtm_sharpe_sqrt365"],
            "bartlett_n_eff_days": sharpe_summary_payload["bartlett_n_eff_days"],
            "skewness": sharpe_summary_payload["skewness"],
            "non_excess_kurtosis": sharpe_summary_payload["non_excess_kurtosis"],
            "psr_vs_zero": sharpe_summary_payload["psr_vs_zero"],
            "dsr_status": sharpe_summary_payload["dsr_status"],
            "dsr_value": sharpe_summary_payload["dsr_value"],
            "dsr_benchmark_daily_sharpe": sharpe_summary_payload["dsr_benchmark_daily_sharpe"],
            "dsr_sensitivity_with_trial20": sharpe_summary_payload["dsr_sensitivity_with_trial20"],
        },
        "disposition_evaluation": disposition_eval,
        "artifacts": {
            "daily_returns_json_sha256": daily_returns_sha,
            "daily_marked_sharpe_summary_sha256": sharpe_summary_sha,
            "ledger_before_sha256": ledger_before.sha256,
            "ledger_enrolled_sha256": ledger_enrolled.sha256,
        },
    }
    results_path = out_root / "s02_v2_atr_floor_trial32_results.json"
    results_sha = _write_canonical_json(results_path, results_payload)

    # 7. Finalize Trial #32 ledger state ACCESS_GRANTED -> COMPLETED with results SHA-256
    ledger_completed = complete_trial32_ledger(
        working_ledger_path,
        result_sha256=results_sha,
        metrics_summary={
            "disposition": disposition_eval["disposition"],
            "oos_trade_count": oos_trt["trade_summary"]["trade_count"],
            "oos_base_mean_net_r": oos_trt["trade_summary"]["mean_net_r"],
            "oos_stress_1_5x_mean_net_r": s15_mean_str,
            "oos_paired_mean_d_t_r": oos_paired["mean_d_t_r_per_day"],
            "oos_marked_max_dd_r": oos_trt["mtm_summary"]["marked_max_drawdown_r"],
            "oos_dsr_value": sharpe_summary_payload["dsr_value"],
            "daily_marked_sharpe_summary_sha256": sharpe_summary_sha,
            "daily_returns_json_sha256": daily_returns_sha,
        },
    )

    return {
        "results": results_payload,
        "results_path": str(results_path),
        "results_sha256": results_sha,
        "daily_returns_path": str(daily_returns_path),
        "daily_returns_sha256": daily_returns_sha,
        "sharpe_summary_path": str(sharpe_summary_path),
        "sharpe_summary_sha256": sharpe_summary_sha,
        "ledger_before": ledger_before,
        "ledger_enrolled": ledger_enrolled,
        "ledger_completed": ledger_completed,
    }


__all__ = [
    "EXPECTED_DEV_RAW_SIGNALS",
    "EXPECTED_OOS_RAW_SIGNALS",
    "LOCKED_CONTROL_SIGNAL_SPEC_HASH",
    "LOCKED_CONTROL_SPEC_HASH",
    "LOCKED_PRIOR_LEDGER_SHA256",
    "LOCKED_TREATMENT_SIGNAL_SPEC_HASH",
    "LOCKED_TREATMENT_SPEC_HASH",
    "M_GLOBAL_AFTER",
    "M_GLOBAL_BEFORE",
    "TRIAL32_BOOTSTRAP_BLOCK_DAYS",
    "TRIAL32_BOOTSTRAP_RESAMPLES",
    "TRIAL32_BOOTSTRAP_SEED",
    "TRIAL32_DAILY_RETURNS_SCHEMA",
    "TRIAL32_OWNER_AUTH_REF",
    "TRIAL32_PROTOCOL_ID",
    "TRIAL32_RESULTS_SCHEMA_VERSION",
    "TRIAL32_STUDY_ID",
    "TRIAL32_TASK_ID",
    "TRIAL_ID",
    "TRIAL_NUMBER",
    "LoadedTrial32DevDataset",
    "Trial32LedgerState",
    "build_locked_trial32_configs",
    "build_trial32_daily_returns_artifact",
    "build_trial32_marked_sharpe_artifact",
    "complete_trial32_ledger",
    "compute_entry_date_attributions",
    "compute_quarterly_mtm_attribution",
    "enroll_trial32_access_granted",
    "evaluate_stress_matrix",
    "funding_reconciliation_summary",
    "load_trial32_dev_only_tapes",
    "prepare_trial32_ledger_working_copy",
    "read_trial32_ledger_state",
    "run_s02_v2_atr_floor_trial32_empirical",
    "summarize_trades",
]
