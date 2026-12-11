"""Track C promotion gates and cumulative trial reconciliation."""

from quant_research._common import D, ResearchError, exact
from quant_research.metrics import deflated_sharpe_ratio
from quant_research.track_a.evaluation import CLOSE, MODES
from quant_research.track_a.gates import GateThresholds, at_least, at_most, promotion_gates

TRACK_C_THRESHOLDS = GateThresholds(
    45,
    4,
    10,
    D("0.15"),
    holding_median_max=72,
    winning_holding_median_min=8,
    holding_p90_max=120,
)
DSR_MINIMUM = D("0.75")
P3_SLOTS = {*(f"TA-{i:02}" for i in range(1, 7)), *(f"TB-{i:02}" for i in range(1, 4))}
WARN = (
    "Reused IS/WF history is program-level development evidence, not a newly untouched OOS sample. "
    "Cumulative DSR does not fully eliminate adaptive selection bias."
)


def rslt(checks):
    return {"status": "PASS" if all(checks.values()) else "FAIL", "checks": checks}


def reconcile(p3_rows, trials):
    completed = {
        row["slot"]: row for row in p3_rows if row["slot"] != "T00" and row["state"] == "COMPLETED"
    }
    if set(completed) != P3_SLOTS or len({row["spec_hash"] for row in completed.values()}) != len(
        completed
    ):
        raise ResearchError(
            "Stage 2 completed non-anchor lineup differs from TA-01..06 and TB-01..03"
        )
    m_p3, m_track_c = len(completed), len(trials)
    m_global = m_p3 + m_track_c
    modes = {}
    for mode in MODES:
        pp = {
            slot: row["metrics_summary"]["modes"][mode]["is_and_wf_daily_sharpe"]
            for slot, row in completed.items()
        }
        historical = {slot: None if value is None else D(value) for slot, value in pp.items()}
        profiles = {
            slot: trial["scenarios"][mode]["is_and_wf_daily_sharpe"]
            for slot, trial in trials.items()
        }
        current = {slot: profile["sharpe"] for slot, profile in profiles.items()}
        modes[mode] = {
            "p3_daily_sharpes": historical,
            "track_c_daily_sharpes": current,
            "dsr_local": {
                slot: deflated_sharpe_ratio(profile, current.values(), m_track_c)
                for slot, profile in profiles.items()
            },
            "dsr_global": {
                slot: deflated_sharpe_ratio(
                    profile, (*historical.values(), *current.values()), m_global
                )
                for slot, profile in profiles.items()
            },
        }
    return {
        "M_P3": m_p3,
        "M_Track_C": m_track_c,
        "M_global": m_global,
        "threshold": DSR_MINIMUM,
        "p3_slots": sorted(completed),
        "track_c_slots": sorted(trials),
        "by_mode": modes,
        "limitations": WARN,
    }


@exact
def gates_1_to_5_and_7(slot, trial, anchor, reconciliation, integrity):
    stats = reconciliation["by_mode"][CLOSE]
    gates = promotion_gates(
        trial,
        anchor,
        stats["dsr_global"][slot],
        integrity=integrity,
        thresholds=TRACK_C_THRESHOLDS,
    )
    base = trial["scenarios"][CLOSE]["wf_pooled"]
    checks = gates[2]["checks"]
    checks["deflated_sharpe_global_at_least_0_75"] = checks.pop("deflated_sharpe_at_least_0_75")
    checks["deflated_sharpe_local_at_least_0_75"] = at_least(
        stats["dsr_local"][slot]["value"], DSR_MINIMUM
    )
    checks["centered_calendar_bootstrap_at_most_0_10"] = at_most(
        base["calendar_block_p_value"], "0.10"
    )
    gates[2] = rslt(checks)
    return gates
