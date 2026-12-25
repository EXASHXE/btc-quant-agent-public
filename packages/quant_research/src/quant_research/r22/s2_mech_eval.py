"""Three-level (L1 / L2 / L3) evaluation, time-block ACTIVITY_MATCHED controls, and verdicts.

Implements:
  - Fixed-rule and strictly training-only expanding-yearly-calibrated (2023 / 2024 / 2025 /
    2026-stub) action schedules for M1, M2, M3 and their exact paired executable peers.
  - Contiguous-block standard errors (7-day = 42 4H-bar blocks covering overlapping 48H
    windows; never i.i.d. SE), plus 14-day block SE robustness check.
  - L1 conditional information: state separation, continuous-feature Spearman IC, multi-year
    stability (2022..2026), incremental horizon-extension attribution (dV_{4->12}, dV_{12->24},
    dV_{24->48}), survival fractions, and M3 UTC settlement-cycle / carry decomposition.
  - L2 paired decision lift vs closest peer, CASH, and time-block ACTIVITY_MATCHED (circular
    48H-multiple block shifts within asset/fold repriced on destination states) under both
    BASE_PROXY and ADVERSE_PROXY (identical BASE decisions repriced).
  - L3 executable single-slot account selection & paired adverse repricing.
  - Objective disposition matrix: Keep-as-Standalone-Rule / Keep-as-H6-Feature / Drop.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .._common import ResearchError
from .s2_mech_contracts import (
    ALL_DEV_YEARS,
    EVAL_START_MS,
    HORIZONS_HOURS,
    MS_DAY,
    OOS_FOLD_STARTS_MS,
    OOS_FOLD_YEARS,
    MechClockRow,
    MechOutcome,
    MechPath,
)
from .s2_mech_pricing import run_single_slot_account

BLOCK_DAYS_PRIMARY = 7  # 42 4H bars = 3.5x max 48H window
BLOCK_DAYS_WIDE = 14  # 84 4H bars = 7.0x max 48H window
BLOCK_MS_PRIMARY = BLOCK_DAYS_PRIMARY * MS_DAY
BLOCK_MS_WIDE = BLOCK_DAYS_WIDE * MS_DAY

# 19 deterministic non-overlapping 48H-multiple circular shifts (12..228 4H bars = 2..38 days)
ACTIVITY_MATCH_SHIFTS_4H: tuple[int, ...] = tuple(12 * k for k in range(1, 20))


# ---------------------------------------------------------------------------
# Pure Math & Contiguous-Block Inference Helpers (Never i.i.d. SE)
# ---------------------------------------------------------------------------


def _quantile_linear(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return float(s[0])
    pos = q * (len(s) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(s[lo])
    frac = pos - lo
    return float(s[lo] * (1.0 - frac) + s[hi] * frac)


def _rank_average_ties(values: Sequence[float]) -> list[float]:
    n = len(values)
    order = sorted(range(n), key=lambda i: values[i])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg_rank = 0.5 * (i + j) + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg_rank
        i = j + 1
    return ranks


def spearman_ic(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Exact Spearman rank correlation with average-rank tie handling."""
    n = len(xs)
    if n < 10 or n != len(ys):
        return None
    rx = _rank_average_ties(xs)
    ry = _rank_average_ties(ys)
    mx = sum(rx) / n
    my = sum(ry) / n
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True))
    dx = sum((a - mx) ** 2 for a in rx)
    dy = sum((b - my) ** 2 for b in ry)
    if dx <= 0.0 or dy <= 0.0:
        return None
    return float(num / math.sqrt(dx * dy))


def block_mean_se(
    pairs: Sequence[tuple[int, float]],
    *,
    block_ms: int = BLOCK_MS_PRIMARY,
) -> dict[str, Any]:
    """Mean and contiguous-block cluster-sandwich SE covering overlapping 48H windows.

    Args:
        pairs: Sequence of ``(decision_ms, value)`` observations.
        block_ms: Contiguous calendar block width (default 7 days = 42 4H bars).
    """
    n = len(pairs)
    if n == 0:
        return {"n": 0, "blocks": 0, "mean": None, "block_se": None, "t_stat": None}
    blocks: dict[int, list[float]] = defaultdict(list)
    total = 0.0
    for ts_ms, val in pairs:
        blocks[ts_ms // block_ms].append(val)
        total += val
    mu = total / n
    g = len(blocks)
    se: float | None = None
    t_stat: float | None = None
    if g > 1:
        ss = sum((sum(vs) - len(vs) * mu) ** 2 for vs in blocks.values())
        se = math.sqrt(ss * g / (g - 1)) / n
        if se > 0.0:
            t_stat = mu / se
    return {
        "n": n,
        "blocks": g,
        "mean": mu,
        "block_se": se,
        "t_stat": t_stat,
    }


# ---------------------------------------------------------------------------
# Mechanism & Paired Executable Peer Action Generators
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArmSpec:
    arm_id: str
    mechanism: str  # "M1", "M2", "M3"
    role: str  # "CANDIDATE", "PEER", "DIAGNOSTIC"
    primary_peer: str | None
    secondary_peer: str | None
    calibrated_oos_only: bool
    description: str


ARM_CATALOG: tuple[ArmSpec, ...] = (
    # M1: Volatility Compression Breakout vs Unconditioned Breakout
    ArmSpec(
        arm_id="M1_COMP_BO_GV",
        mechanism="M1",
        role="CANDIDATE",
        primary_peer="M1_PEER_UNCOND_BO",
        secondary_peer=None,
        calibrated_oos_only=False,
        description="12-bar 4H close breakout conditioned on prior H5-A G-V compression (streak>=1).",
    ),
    ArmSpec(
        arm_id="M1_PEER_UNCOND_BO",
        mechanism="M1",
        role="PEER",
        primary_peer=None,
        secondary_peer=None,
        calibrated_oos_only=False,
        description="Unconditioned 12-bar 4H close breakout (exact closest peer for M1).",
    ),
    ArmSpec(
        arm_id="M1_COMP_BO_Q40",
        mechanism="M1",
        role="CANDIDATE",
        primary_peer="M1_PEER_UNCOND_BO",
        secondary_peer=None,
        calibrated_oos_only=True,
        description="12-bar 4H close breakout conditioned on expanding training-only Q60 prior compression score.",
    ),
    ArmSpec(
        arm_id="M1_COMP_BO_GV_24",
        mechanism="M1",
        role="DIAGNOSTIC",
        primary_peer="M1_PEER_UNCOND_BO_24",
        secondary_peer=None,
        calibrated_oos_only=False,
        description="24-bar 4H close breakout conditioned on prior H5-A G-V compression (lookback check).",
    ),
    ArmSpec(
        arm_id="M1_PEER_UNCOND_BO_24",
        mechanism="M1",
        role="PEER",
        primary_peer=None,
        secondary_peer=None,
        calibrated_oos_only=False,
        description="Unconditioned 24-bar 4H close breakout peer.",
    ),
    # M2: Extreme Excursion Rejection vs Continuation (exact same excursion threshold!)
    ArmSpec(
        arm_id="M2_FADE_REJ",
        mechanism="M2",
        role="CANDIDATE",
        primary_peer="M2_CONT_REJ",
        secondary_peer="M2_CONT_ALL_EXC",
        calibrated_oos_only=False,
        description="Fade extreme excursion (abs_exc>=2.0 ATR, range>=1.0 ATR) with bar-close rejection (>=0.50).",
    ),
    ArmSpec(
        arm_id="M2_CONT_REJ",
        mechanism="M2",
        role="PEER",
        primary_peer=None,
        secondary_peer=None,
        calibrated_oos_only=False,
        description="Continuation on the exact same extreme-excursion + bar-close rejection clocks.",
    ),
    ArmSpec(
        arm_id="M2_CONT_ALL_EXC",
        mechanism="M2",
        role="PEER",
        primary_peer=None,
        secondary_peer=None,
        calibrated_oos_only=False,
        description="Continuation on ALL extreme-excursion bars at the exact same threshold (abs_exc>=2.0 ATR).",
    ),
    ArmSpec(
        arm_id="M2_FADE_ALL_EXC",
        mechanism="M2",
        role="DIAGNOSTIC",
        primary_peer="M2_CONT_ALL_EXC",
        secondary_peer=None,
        calibrated_oos_only=False,
        description="Unconditioned fade on ALL extreme-excursion bars (isolates rejection filter value).",
    ),
    ArmSpec(
        arm_id="M2_FADE_REJ_Q85",
        mechanism="M2",
        role="CANDIDATE",
        primary_peer="M2_CONT_REJ_Q85",
        secondary_peer="M2_CONT_ALL_Q85",
        calibrated_oos_only=True,
        description="Fade extreme excursion (>= training-only Q85 abs_exc) with bar-close rejection (>=0.50).",
    ),
    ArmSpec(
        arm_id="M2_CONT_REJ_Q85",
        mechanism="M2",
        role="PEER",
        primary_peer=None,
        secondary_peer=None,
        calibrated_oos_only=True,
        description="Continuation on the exact same Q85 extreme-excursion + rejection clocks.",
    ),
    ArmSpec(
        arm_id="M2_CONT_ALL_Q85",
        mechanism="M2",
        role="PEER",
        primary_peer=None,
        secondary_peer=None,
        calibrated_oos_only=True,
        description="Continuation on ALL Q85 extreme-excursion clocks (exact same threshold).",
    ),
    # M3: Spot-Perp Basis & Released Funding Dislocation vs Matched Price-Only Peer
    ArmSpec(
        arm_id="M3_DISLOC_FADE",
        mechanism="M3",
        role="CANDIDATE",
        primary_peer="M3_PEER_PRICE_FADE",
        secondary_peer=None,
        calibrated_oos_only=False,
        description="Fade spot-perp basis / premium / released-funding dislocation (|composite_z|>=1.5).",
    ),
    ArmSpec(
        arm_id="M3_PEER_PRICE_FADE",
        mechanism="M3",
        role="PEER",
        primary_peer=None,
        secondary_peer=None,
        calibrated_oos_only=False,
        description="Matched price-only fade peer (|perp_ema_stretch_zscore|>=1.5, zero spot/funding).",
    ),
    ArmSpec(
        arm_id="M3_PRICE_PLUS_BASIS",
        mechanism="M3",
        role="CANDIDATE",
        primary_peer="M3_PEER_PRICE_FADE",
        secondary_peer=None,
        calibrated_oos_only=False,
        description="Same price-stretch triggers conditioned on confirming basis/funding dislocation (|z|>=1.0).",
    ),
    ArmSpec(
        arm_id="M3_DISLOC_CONT",
        mechanism="M3",
        role="DIAGNOSTIC",
        primary_peer="M3_PEER_PRICE_FADE",
        secondary_peer=None,
        calibrated_oos_only=False,
        description="Opposite-sign check: trade WITH basis/funding dislocation (|composite_z|>=1.5).",
    ),
    ArmSpec(
        arm_id="M3_DISLOC_FADE_Q85",
        mechanism="M3",
        role="CANDIDATE",
        primary_peer="M3_PEER_PRICE_FADE_Q85",
        secondary_peer=None,
        calibrated_oos_only=True,
        description="Fade basis/funding dislocation above expanding training-only Q85 |composite_z|.",
    ),
    ArmSpec(
        arm_id="M3_PEER_PRICE_FADE_Q85",
        mechanism="M3",
        role="PEER",
        primary_peer=None,
        secondary_peer=None,
        calibrated_oos_only=True,
        description="Matched price-only fade above expanding training-only Q85 |perp_ema_stretch_zscore|.",
    ),
)

ARM_BY_ID: dict[str, ArmSpec] = {spec.arm_id: spec for spec in ARM_CATALOG}


def generate_mechanism_actions(
    rows: Sequence[MechClockRow],
) -> tuple[dict[str, dict[int, int]], dict[str, Any]]:
    """Generate strictly causal action maps ``{arm_id: {decision_ms: side}}`` + calibration log.

    All calibrated quantile thresholds are fit strictly on training rows with
    ``decision_ms < fold_start_ms`` (zero future peeking across 2023/2024/2025/2026-stub).
    """
    actions: dict[str, dict[int, int]] = {spec.arm_id: {} for spec in ARM_CATALOG}
    calibration_log: dict[str, list[dict[str, Any]]] = {
        "M1_Q60_comp_score": [],
        "M2_Q85_abs_excursion": [],
        "M3_Q85_composite_z": [],
        "M3_Q85_price_stretch_z": [],
    }

    # Pre-compute strictly training-only expanding thresholds per OOS fold year
    fold_thresholds: dict[int, dict[str, float | None]] = {}
    for fold_year, fold_start_ms in zip(OOS_FOLD_YEARS, OOS_FOLD_STARTS_MS, strict=True):
        train_rows = [r for r in rows if r.decision_ms < fold_start_ms]

        m1_scores = [
            r.features["m1_prior_comp_score"]
            for r in train_rows
            if r.features.get("m1_breakout_dir_12") in (-1.0, 1.0)
            and r.features.get("m1_prior_comp_score") is not None
        ]
        q_m1 = _quantile_linear([float(x) for x in m1_scores if x is not None], 0.60)

        m2_excs = [
            r.features["m2_abs_excursion_atr"]
            for r in train_rows
            if r.features.get("m2_abs_excursion_atr") is not None
            and (r.features.get("m2_range_zscore_4h") or 0.0) >= 1.0
            and r.features.get("m2_excursion_dir") in (-1.0, 1.0)
        ]
        q_m2 = _quantile_linear([float(x) for x in m2_excs if x is not None], 0.85)

        m3_cz = [
            abs(float(r.features["m3_basis_funding_composite_z"]))
            for r in train_rows
            if r.features.get("m3_basis_funding_composite_z") is not None
        ]
        q_m3_c = _quantile_linear(m3_cz, 0.85)

        m3_pz = [
            abs(float(r.features["m3_perp_ema_stretch_zscore"]))
            for r in train_rows
            if r.features.get("m3_perp_ema_stretch_zscore") is not None
        ]
        q_m3_p = _quantile_linear(m3_pz, 0.85)

        fold_thresholds[fold_year] = {
            "m1_q60": q_m1,
            "m2_q85": q_m2,
            "m3_comp_q85": q_m3_c,
            "m3_price_q85": q_m3_p,
        }
        calibration_log["M1_Q60_comp_score"].append(
            {"fold_year": fold_year, "train_n": len(m1_scores), "threshold": q_m1}
        )
        calibration_log["M2_Q85_abs_excursion"].append(
            {"fold_year": fold_year, "train_n": len(m2_excs), "threshold": q_m2}
        )
        calibration_log["M3_Q85_composite_z"].append(
            {"fold_year": fold_year, "train_n": len(m3_cz), "threshold": q_m3_c}
        )
        calibration_log["M3_Q85_price_stretch_z"].append(
            {"fold_year": fold_year, "train_n": len(m3_pz), "threshold": q_m3_p}
        )

    for r in rows:
        t = r.decision_ms
        f = r.features
        yr = r.year
        th = fold_thresholds.get(yr)

        # --- M1 ---
        bo12_raw = f.get("m1_breakout_dir_12")
        bo12 = int(bo12_raw) if bo12_raw in (-1.0, 1.0) else 0
        prior_comp = f.get("m1_prior_comp_active")
        prior_score = f.get("m1_prior_comp_score")

        actions["M1_PEER_UNCOND_BO"][t] = bo12
        actions["M1_COMP_BO_GV"][t] = bo12 if (bo12 != 0 and prior_comp == 1.0) else 0
        if th is not None and th["m1_q60"] is not None and bo12 != 0 and prior_score is not None:
            actions["M1_COMP_BO_Q40"][t] = bo12 if prior_score >= th["m1_q60"] else 0
        else:
            actions["M1_COMP_BO_Q40"][t] = 0

        bo24_raw = f.get("m1_breakout_dir_24")
        bo24 = int(bo24_raw) if bo24_raw in (-1.0, 1.0) else 0
        actions["M1_PEER_UNCOND_BO_24"][t] = bo24
        actions["M1_COMP_BO_GV_24"][t] = bo24 if (bo24 != 0 and prior_comp == 1.0) else 0

        # --- M2 ---
        exc_dir_raw = f.get("m2_excursion_dir")
        exc_dir = int(exc_dir_raw) if exc_dir_raw in (-1.0, 1.0) else 0
        abs_exc = f.get("m2_abs_excursion_atr")
        rng_z = f.get("m2_range_zscore_4h")
        rej_ratio = f.get("m2_rejection_ratio")

        is_exc_fixed = (
            exc_dir != 0
            and abs_exc is not None
            and rng_z is not None
            and abs_exc >= 2.0
            and rng_z >= 1.0
        )
        is_rej_fixed = is_exc_fixed and (rej_ratio is not None and rej_ratio >= 0.50)

        actions["M2_CONT_ALL_EXC"][t] = exc_dir if is_exc_fixed else 0
        actions["M2_FADE_ALL_EXC"][t] = -exc_dir if is_exc_fixed else 0
        actions["M2_CONT_REJ"][t] = exc_dir if is_rej_fixed else 0
        actions["M2_FADE_REJ"][t] = -exc_dir if is_rej_fixed else 0

        if (
            th is not None
            and th["m2_q85"] is not None
            and exc_dir != 0
            and abs_exc is not None
            and rng_z is not None
            and rng_z >= 1.0
            and abs_exc >= th["m2_q85"]
        ):
            is_rej_q = rej_ratio is not None and rej_ratio >= 0.50
            actions["M2_CONT_ALL_Q85"][t] = exc_dir
            actions["M2_CONT_REJ_Q85"][t] = exc_dir if is_rej_q else 0
            actions["M2_FADE_REJ_Q85"][t] = -exc_dir if is_rej_q else 0
        else:
            actions["M2_CONT_ALL_Q85"][t] = 0
            actions["M2_CONT_REJ_Q85"][t] = 0
            actions["M2_FADE_REJ_Q85"][t] = 0

        # --- M3 ---
        cz = f.get("m3_basis_funding_composite_z")
        pz = f.get("m3_perp_ema_stretch_zscore")

        if cz is not None and abs(cz) >= 1.5:
            sgn_c = 1 if cz > 0.0 else -1
            actions["M3_DISLOC_FADE"][t] = -sgn_c
            actions["M3_DISLOC_CONT"][t] = sgn_c
        else:
            actions["M3_DISLOC_FADE"][t] = 0
            actions["M3_DISLOC_CONT"][t] = 0

        if pz is not None and abs(pz) >= 1.5:
            sgn_p = 1 if pz > 0.0 else -1
            actions["M3_PEER_PRICE_FADE"][t] = -sgn_p
            confirm_basis = cz is not None and (cz * sgn_p > 0.0) and abs(cz) >= 1.0
            actions["M3_PRICE_PLUS_BASIS"][t] = -sgn_p if confirm_basis else 0
        else:
            actions["M3_PEER_PRICE_FADE"][t] = 0
            actions["M3_PRICE_PLUS_BASIS"][t] = 0

        if th is not None and th["m3_comp_q85"] is not None and cz is not None and abs(cz) >= th["m3_comp_q85"]:
            actions["M3_DISLOC_FADE_Q85"][t] = -1 if cz > 0.0 else 1
        else:
            actions["M3_DISLOC_FADE_Q85"][t] = 0

        if th is not None and th["m3_price_q85"] is not None and pz is not None and abs(pz) >= th["m3_price_q85"]:
            actions["M3_PEER_PRICE_FADE_Q85"][t] = -1 if pz > 0.0 else 1
        else:
            actions["M3_PEER_PRICE_FADE_Q85"][t] = 0

    return actions, calibration_log


# ---------------------------------------------------------------------------
# Outcome Lookup Helper (Exact Nonfill/Flat = 0 P&L, Honest Unsupported Masking)
# ---------------------------------------------------------------------------


def _lookup_usdt_r(
    outcomes: Mapping[tuple[int, int, int], MechOutcome],
    decision_ms: int,
    side: int,
    horizon_hours: int,
) -> tuple[float, float] | None:
    """Fast zero-allocation lookup returning ``(net_usdt, net_r)`` or ``None`` if unsupported."""
    if side == 0:
        return 0.0, 0.0
    o = outcomes[(decision_ms, side, horizon_hours)]
    if o.unsupported_reason is not None or o.net_usdt is None or o.net_r is None:
        return None
    return float(o.net_usdt), float(o.net_r)


# ---------------------------------------------------------------------------
# L1 · Conditional Information, Yearly Stability & Horizon Attribution
# ---------------------------------------------------------------------------


def _summarize_active_outcomes(
    rows: Sequence[MechClockRow],
    arm_actions: Mapping[int, int],
    outcomes: Mapping[tuple[int, int, int], MechOutcome],
    horizon_hours: int,
    path: MechPath,
) -> dict[str, Any]:
    active_usdt: list[tuple[int, float]] = []
    active_r: list[tuple[int, float]] = []
    long_usdt: list[tuple[int, float]] = []
    short_usdt: list[tuple[int, float]] = []
    gross_vals: list[float] = []
    fee_vals: list[float] = []
    impact_vals: list[float] = []
    funding_vals: list[float] = []
    wins = 0
    filled_n = 0
    time_exit_n = 0
    stop_exit_n = 0
    intended = 0
    unsupported = 0
    by_year: dict[int, list[tuple[int, float]]] = defaultdict(list)

    for r in rows:
        act = arm_actions.get(r.decision_ms, 0)
        if act == 0:
            continue
        intended += 1
        o = outcomes[(r.decision_ms, act, horizon_hours)]
        if o.unsupported_reason is not None or o.net_usdt is None or o.net_r is None:
            unsupported += 1
            continue
        u = float(o.net_usdt)
        nr = float(o.net_r)
        active_usdt.append((r.decision_ms, u))
        active_r.append((r.decision_ms, nr))
        by_year[r.year].append((r.decision_ms, u))
        if act == 1:
            long_usdt.append((r.decision_ms, u))
        else:
            short_usdt.append((r.decision_ms, u))
        if u > 0.0:
            wins += 1
        if o.filled_qty is not None and o.filled_qty > 0:
            filled_n += 1
        if o.exit_reason == "TIME":
            time_exit_n += 1
        elif o.exit_reason in ("PROTECTIVE", "FORCED"):
            stop_exit_n += 1
        gross_vals.append(float(o.gross_usdt or 0))
        fee_vals.append(float(o.fees or 0))
        impact_vals.append(float(o.impact or 0))
        funding_vals.append(float(o.funding or 0))

    sup = len(active_usdt)
    st_u = block_mean_se(active_usdt, block_ms=BLOCK_MS_PRIMARY)
    st_u_wide = block_mean_se(active_usdt, block_ms=BLOCK_MS_WIDE)
    st_r = block_mean_se(active_r, block_ms=BLOCK_MS_PRIMARY)
    st_long = block_mean_se(long_usdt, block_ms=BLOCK_MS_PRIMARY)
    st_short = block_mean_se(short_usdt, block_ms=BLOCK_MS_PRIMARY)

    yearly_summary: dict[str, Any] = {}
    pos_years = 0
    nonempty_years = 0
    for y in ALL_DEV_YEARS:
        yp = by_year.get(y, [])
        if yp:
            nonempty_years += 1
            ym = sum(v for _, v in yp) / len(yp)
            if ym > 0.0:
                pos_years += 1
            yearly_summary[str(y)] = {
                "supported": len(yp),
                "mean_net_usdt": ym,
                "win_rate": sum(1 for _, v in yp if v > 0.0) / len(yp),
            }
        else:
            yearly_summary[str(y)] = {"supported": 0, "mean_net_usdt": None, "win_rate": None}

    return {
        "intended": intended,
        "supported": sup,
        "unsupported": unsupported,
        "fill_rate": (filled_n / sup) if sup else None,
        "survival_to_time_exit_rate": (time_exit_n / sup) if sup else None,
        "stop_out_rate": (stop_exit_n / sup) if sup else None,
        "win_rate": (wins / sup) if sup else None,
        "mean_net_usdt": st_u["mean"],
        "block_se_usdt": st_u["block_se"],
        "block_14d_se_usdt": st_u_wide["block_se"],
        "t_stat_block": st_u["t_stat"],
        "blocks_7d": st_u["blocks"],
        "mean_net_r": st_r["mean"],
        "block_se_r": st_r["block_se"],
        "mean_gross_usdt": (sum(gross_vals) / sup) if sup else None,
        "mean_fees_usdt": (sum(fee_vals) / sup) if sup else None,
        "mean_impact_usdt": (sum(impact_vals) / sup) if sup else None,
        "mean_funding_usdt": (sum(funding_vals) / sup) if sup else None,
        "mean_price_after_cost_usdt": (
            (sum(gross_vals) - sum(fee_vals) - sum(impact_vals)) / sup if sup else None
        ),
        "long": {"n": st_long["n"], "mean_net_usdt": st_long["mean"], "t_stat": st_long["t_stat"]},
        "short": {
            "n": st_short["n"],
            "mean_net_usdt": st_short["mean"],
            "t_stat": st_short["t_stat"],
        },
        "yearly": yearly_summary,
        "positive_years": pos_years,
        "active_years": nonempty_years,
        "positive_year_share": (pos_years / nonempty_years) if nonempty_years else None,
    }


def compute_horizon_attribution(
    rows: Sequence[MechClockRow],
    arm_actions: Mapping[int, int],
    outcomes: Mapping[tuple[int, int, int], MechOutcome],
    path: MechPath,
) -> dict[str, Any]:
    """Compute exact paired incremental horizon-extension value dV_{4->12}, dV_{12->24}, dV_{24->48}."""
    steps = ((4, 12), (12, 24), (24, 48))
    attr: dict[str, Any] = {}
    joint_4_to_48: list[tuple[int, float]] = []

    for h1, h2 in steps:
        dv_u: list[tuple[int, float]] = []
        dv_r: list[tuple[int, float]] = []
        dv_funding: list[float] = []
        dv_price_net: list[float] = []
        survived_at_h1 = 0
        for r in rows:
            act = arm_actions.get(r.decision_ms, 0)
            if act == 0:
                continue
            o1 = outcomes[(r.decision_ms, act, h1)]
            o2 = outcomes[(r.decision_ms, act, h2)]
            if (
                o1.unsupported_reason is not None
                or o2.unsupported_reason is not None
                or o1.net_usdt is None
                or o2.net_usdt is None
                or o1.net_r is None
                or o2.net_r is None
            ):
                continue
            if o1.exit_reason == "TIME":
                survived_at_h1 += 1
            dv_u.append((r.decision_ms, float(o2.net_usdt - o1.net_usdt)))
            dv_r.append((r.decision_ms, float(o2.net_r - o1.net_r)))
            f1 = float(o1.funding or 0)
            f2 = float(o2.funding or 0)
            dv_funding.append(f2 - f1)
            dv_price_net.append((float(o2.net_usdt) - f2) - (float(o1.net_usdt) - f1))

        st_u = block_mean_se(dv_u)
        st_r = block_mean_se(dv_r)
        n = len(dv_u)
        attr[f"dV_{h1}to{h2}"] = {
            "supported_pairs": n,
            "survived_at_start_count": survived_at_h1,
            "survived_at_start_rate": (survived_at_h1 / n) if n else None,
            "mean_dv_usdt": st_u["mean"],
            "block_se_usdt": st_u["block_se"],
            "t_stat_block": st_u["t_stat"],
            "mean_dv_r": st_r["mean"],
            "mean_dv_price_after_cost_usdt": (sum(dv_price_net) / n) if n else None,
            "mean_dv_funding_usdt": (sum(dv_funding) / n) if n else None,
        }

    # Joint 4->48 check on clocks supported across ALL 4 horizons
    step_means_joint: dict[str, float | None] = {}
    joint_rows = []
    for r in rows:
        act = arm_actions.get(r.decision_ms, 0)
        if act == 0:
            continue
        outs = [outcomes[(r.decision_ms, act, h)] for h in HORIZONS_HOURS]
        if all(o.unsupported_reason is None and o.net_usdt is not None for o in outs):
            joint_rows.append((r.decision_ms, outs))
            joint_4_to_48.append((r.decision_ms, float(outs[-1].net_usdt - outs[0].net_usdt)))  # type: ignore[operator]
    if joint_rows:
        for idx_s, (h1, h2) in enumerate(steps):
            step_means_joint[f"dV_{h1}to{h2}_joint"] = (
                sum(float(outs[idx_s + 1].net_usdt - outs[idx_s].net_usdt) for _, outs in joint_rows)  # type: ignore[operator]
                / len(joint_rows)
            )
    st_tot = block_mean_se(joint_4_to_48)
    attr["total_4to48_joint"] = {
        "supported_joint": len(joint_rows),
        "mean_dv_usdt": st_tot["mean"],
        "block_se_usdt": st_tot["block_se"],
        "t_stat_block": st_tot["t_stat"],
        **step_means_joint,
    }

    # Classify horizon profile cleanly
    dv_vals = [attr[f"dV_{h1}to{h2}"]["mean_dv_usdt"] for h1, h2 in steps]
    if all(v is not None for v in dv_vals):
        v4_12, v12_24, v24_48 = (float(v) for v in dv_vals)  # type: ignore[arg-type]
        if v24_48 > 0.0 and (v12_24 + v24_48) > 0.0:
            profile = "MULTI_DAY_PERSISTENT_24H_48H"
        elif v12_24 > 0.0 and v24_48 <= 0.0:
            profile = "INTERMEDIATE_12H_24H"
        elif v4_12 > 0.0 and v12_24 <= 0.0 and v24_48 <= 0.0:
            profile = "SHORT_LIVED_4H_12H"
        elif v4_12 <= 0.0 and v12_24 <= 0.0 and v24_48 <= 0.0:
            profile = "FRONT_LOADED_OR_DECAYING_4H"
        else:
            profile = "MIXED_NON_MONOTONIC"
    else:
        profile = "INSUFFICIENT_DATA"
    attr["horizon_profile"] = profile
    return attr


def compute_l1_information(
    rows: Sequence[MechClockRow],
    actions: Mapping[str, Mapping[int, int]],
    outcomes_base: Mapping[tuple[int, int, int], MechOutcome],
    path_base: MechPath,
) -> dict[str, Any]:
    """L1: Conditional payoff separation, continuous-feature IC, yearly stability, and dV."""
    by_arm: dict[str, Any] = {}
    for spec in ARM_CATALOG:
        eval_rows = [r for r in rows if (not spec.calibrated_oos_only or r.year >= OOS_FOLD_YEARS[0])]
        arm_act = actions[spec.arm_id]
        per_h = {
            f"{h}H": _summarize_active_outcomes(eval_rows, arm_act, outcomes_base, h, path_base)
            for h in HORIZONS_HOURS
        }
        by_arm[spec.arm_id] = {
            "mechanism": spec.mechanism,
            "role": spec.role,
            "window": "OOS_2023_2026" if spec.calibrated_oos_only else "DEV_2022_2026",
            "by_horizon": per_h,
            "horizon_attribution": compute_horizon_attribution(
                eval_rows, arm_act, outcomes_base, path_base
            ),
        }

    # Conditional state separation & continuous feature Spearman IC per mechanism x horizon
    mechanism_diagnostics: dict[str, Any] = {"M1": {}, "M2": {}, "M3": {}}
    for h in HORIZONS_HOURS:
        hk = f"{h}H"
        # M1: On breakouts, compressed vs non-compressed separation + Spearman IC(prior_comp_score, bo_net_r)
        m1_comp_u: list[tuple[int, float]] = []
        m1_noncomp_u: list[tuple[int, float]] = []
        m1_ic_x: list[float] = []
        m1_ic_y: list[float] = []
        for r in rows:
            bo = actions["M1_PEER_UNCOND_BO"].get(r.decision_ms, 0)
            if bo == 0:
                continue
            o = outcomes_base[(r.decision_ms, bo, h)]
            if o.unsupported_reason is not None or o.net_usdt is None or o.net_r is None:
                continue
            if r.features.get("m1_prior_comp_active") == 1.0:
                m1_comp_u.append((r.decision_ms, float(o.net_usdt)))
            elif r.features.get("m1_prior_comp_active") == 0.0:
                m1_noncomp_u.append((r.decision_ms, float(o.net_usdt)))
            sc = r.features.get("m1_prior_comp_score")
            if sc is not None:
                m1_ic_x.append(sc)
                m1_ic_y.append(float(o.net_r))

        st_c = block_mean_se(m1_comp_u)
        st_nc = block_mean_se(m1_noncomp_u)
        sep_m1 = (
            (st_c["mean"] - st_nc["mean"])
            if (st_c["mean"] is not None and st_nc["mean"] is not None)
            else None
        )
        mechanism_diagnostics["M1"][hk] = {
            "compressed_bo_n": st_c["n"],
            "compressed_bo_mean_usdt": st_c["mean"],
            "compressed_bo_t_block": st_c["t_stat"],
            "noncompressed_bo_n": st_nc["n"],
            "noncompressed_bo_mean_usdt": st_nc["mean"],
            "noncompressed_bo_t_block": st_nc["t_stat"],
            "compressed_minus_noncompressed_usdt": sep_m1,
            "prior_comp_score_spearman_ic": spearman_ic(m1_ic_x, m1_ic_y),
            "ic_n": len(m1_ic_x),
        }

        # M2: On extreme excursions, fade vs continue separation + rejection IC
        m2_rej_diff: list[tuple[int, float]] = []
        m2_ic_x: list[float] = []
        m2_ic_y: list[float] = []
        for r in rows:
            ol = outcomes_base[(r.decision_ms, 1, h)]
            os_ = outcomes_base[(r.decision_ms, -1, h)]
            if (
                ol.unsupported_reason is not None
                or os_.unsupported_reason is not None
                or ol.net_usdt is None
                or os_.net_usdt is None
                or ol.net_r is None
                or os_.net_r is None
            ):
                continue
            sc_rej = r.features.get("m2_signed_rejection_score")
            if sc_rej is not None:
                m2_ic_x.append(sc_rej)
                m2_ic_y.append(float(ol.net_r - os_.net_r))
            fade_act = actions["M2_FADE_REJ"].get(r.decision_ms, 0)
            if fade_act != 0:
                o_fade = ol if fade_act == 1 else os_
                o_cont = os_ if fade_act == 1 else ol
                m2_rej_diff.append((r.decision_ms, float(o_fade.net_usdt - o_cont.net_usdt)))

        st_m2_diff = block_mean_se(m2_rej_diff)
        mechanism_diagnostics["M2"][hk] = {
            "rejected_extreme_n": st_m2_diff["n"],
            "fade_minus_continue_usdt": st_m2_diff["mean"],
            "fade_minus_continue_block_se": st_m2_diff["block_se"],
            "fade_minus_continue_t_block": st_m2_diff["t_stat"],
            "signed_rejection_score_spearman_ic": spearman_ic(m2_ic_x, m2_ic_y),
            "ic_n": len(m2_ic_x),
        }

        # M3: Dislocation IC + UTC settlement-cycle & carry vs price decomposition
        m3_ic_x: list[float] = []
        m3_ic_y: list[float] = []
        settle_u: list[tuple[int, float]] = []
        settle_fund: list[float] = []
        settle_px: list[float] = []
        mid_u: list[tuple[int, float]] = []
        mid_fund: list[float] = []
        mid_px: list[float] = []
        cadence_non8_n = 0
        for r in rows:
            ol = outcomes_base[(r.decision_ms, 1, h)]
            os_ = outcomes_base[(r.decision_ms, -1, h)]
            if (
                ol.unsupported_reason is not None
                or os_.unsupported_reason is not None
                or ol.net_usdt is None
                or os_.net_usdt is None
                or ol.net_r is None
                or os_.net_r is None
            ):
                continue
            cz = r.features.get("m3_basis_funding_composite_z")
            if cz is not None:
                # Negative cz predicts long > short under fade hypothesis
                m3_ic_x.append(-cz)
                m3_ic_y.append(float(ol.net_r - os_.net_r))
            m3_act = actions["M3_DISLOC_FADE"].get(r.decision_ms, 0)
            if m3_act != 0:
                o_m3 = ol if m3_act == 1 else os_
                u = float(o_m3.net_usdt)
                fu = float(o_m3.funding or 0)
                px = u - fu
                if r.features.get("m3_funding_interval_hours") not in (None, 8.0):
                    cadence_non8_n += 1
                if r.features.get("m3_is_settlement_clock") == 1.0:
                    settle_u.append((r.decision_ms, u))
                    settle_fund.append(fu)
                    settle_px.append(px)
                else:
                    mid_u.append((r.decision_ms, u))
                    mid_fund.append(fu)
                    mid_px.append(px)

        st_set = block_mean_se(settle_u)
        st_mid = block_mean_se(mid_u)
        mechanism_diagnostics["M3"][hk] = {
            "neg_composite_z_spearman_ic": spearman_ic(m3_ic_x, m3_ic_y),
            "ic_n": len(m3_ic_x),
            "settlement_clock_00_08_16": {
                "n": st_set["n"],
                "mean_net_usdt": st_set["mean"],
                "t_block": st_set["t_stat"],
                "mean_price_after_cost_usdt": (sum(settle_px) / len(settle_px))
                if settle_px
                else None,
                "mean_funding_usdt": (sum(settle_fund) / len(settle_fund)) if settle_fund else None,
            },
            "mid_cycle_clock_04_12_20": {
                "n": st_mid["n"],
                "mean_net_usdt": st_mid["mean"],
                "t_block": st_mid["t_stat"],
                "mean_price_after_cost_usdt": (sum(mid_px) / len(mid_px)) if mid_px else None,
                "mean_funding_usdt": (sum(mid_fund) / len(mid_fund)) if mid_fund else None,
            },
            "non_8h_cadence_active_count": cadence_non8_n,
        }

    return {"by_arm": by_arm, "mechanism_diagnostics": mechanism_diagnostics}


# ---------------------------------------------------------------------------
# L2 · Paired Decision Lift (Peer, CASH, Time-Block ACTIVITY_MATCHED)
# ---------------------------------------------------------------------------


def paired_lift_vs_peer(
    rows: Sequence[MechClockRow],
    cand_actions: Mapping[int, int],
    peer_actions: Mapping[int, int],
    outcomes: Mapping[tuple[int, int, int], MechOutcome],
    horizon_hours: int,
    path: MechPath,
) -> dict[str, Any]:
    """Paired common-clock lift ``cand - peer`` with contiguous-block SE."""
    all_deltas: list[tuple[int, float]] = []
    disagreed_deltas: list[tuple[int, float]] = []
    cand_active_deltas: list[tuple[int, float]] = []
    cand_net_r: list[float] = []
    peer_net_r: list[float] = []
    unsupported = 0
    disagree_n = 0

    for r in rows:
        t = r.decision_ms
        a = cand_actions.get(t, 0)
        b = peer_actions.get(t, 0)
        if a != b:
            disagree_n += 1
        va = _lookup_usdt_r(outcomes, t, a, horizon_hours)
        vb = _lookup_usdt_r(outcomes, t, b, horizon_hours)
        if va is None or vb is None:
            unsupported += 1
            continue
        diff = va[0] - vb[0]
        all_deltas.append((t, diff))
        cand_net_r.append(va[1])
        peer_net_r.append(vb[1])
        if a != b:
            disagreed_deltas.append((t, diff))
        if a != 0:
            cand_active_deltas.append((t, va[0]))

    st_all = block_mean_se(all_deltas, block_ms=BLOCK_MS_PRIMARY)
    st_all_wide = block_mean_se(all_deltas, block_ms=BLOCK_MS_WIDE)
    st_dis = block_mean_se(disagreed_deltas, block_ms=BLOCK_MS_PRIMARY)
    sup = st_all["n"]
    return {
        "clocks": len(rows),
        "supported": sup,
        "unsupported": unsupported,
        "disagreement_rate": (disagree_n / len(rows)) if rows else None,
        "disagreed_supported": st_dis["n"],
        "lift_usdt_per_clock": st_all["mean"],
        "block_se_usdt": st_all["block_se"],
        "block_14d_se_usdt": st_all_wide["block_se"],
        "t_stat_block": st_all["t_stat"],
        "blocks_7d": st_all["blocks"],
        "total_lift_usdt": sum(v for _, v in all_deltas),
        "lift_usdt_per_disagreed": st_dis["mean"],
        "disagreed_block_se_usdt": st_dis["block_se"],
        "disagreed_t_stat_block": st_dis["t_stat"],
        "cand_mean_net_r_per_clock": (sum(cand_net_r) / sup) if sup else None,
        "peer_mean_net_r_per_clock": (sum(peer_net_r) / sup) if sup else None,
    }


def paired_lift_vs_activity_matched(
    rows: Sequence[MechClockRow],
    cand_actions: Mapping[int, int],
    outcomes: Mapping[tuple[int, int, int], MechOutcome],
    horizon_hours: int,
    path: MechPath,
    *,
    shifts_4h: Sequence[int] = ACTIVITY_MATCH_SHIFTS_4H,
) -> dict[str, Any]:
    """Time-block ACTIVITY_MATCHED null control (within asset/year circular 48H-multiple shifts).

    Preserves exact within-year intended activity count, long/short mix, and local temporal
    clustering, repricing each shifted intended action on the destination clock's exact state.
    """
    by_year: dict[int, list[MechClockRow]] = defaultdict(list)
    for r in rows:
        by_year[r.year].append(r)

    per_shift_totals: list[float] = [0.0] * len(shifts_4h)
    per_shift_counts: list[int] = [0] * len(shifts_4h)
    cand_minus_null_pairs: list[tuple[int, float]] = []
    cand_supported_vals: list[float] = []
    null_mean_vals: list[float] = []
    unsupported_cand = 0

    for yr in sorted(by_year):
        yr_rows = by_year[yr]
        m = len(yr_rows)
        if m == 0:
            continue
        act_seq = [cand_actions.get(r.decision_ms, 0) for r in yr_rows]
        for i, r in enumerate(yr_rows):
            t = r.decision_ms
            a_cand = act_seq[i]
            vc = _lookup_usdt_r(outcomes, t, a_cand, horizon_hours)
            if vc is None:
                unsupported_cand += 1
                continue
            cand_u = vc[0]

            shift_vals_i: list[float] = []
            for s_idx, sh in enumerate(shifts_4h):
                eff_sh = sh % m
                if eff_sh == 0 and m > 1:
                    eff_sh = 1
                a_sh = act_seq[(i - eff_sh) % m]
                vsh = _lookup_usdt_r(outcomes, t, a_sh, horizon_hours)
                if vsh is None:
                    continue
                v_sh = vsh[0]
                shift_vals_i.append(v_sh)
                per_shift_totals[s_idx] += v_sh
                per_shift_counts[s_idx] += 1

            if shift_vals_i:
                null_u = sum(shift_vals_i) / len(shift_vals_i)
                cand_minus_null_pairs.append((t, cand_u - null_u))
                cand_supported_vals.append(cand_u)
                null_mean_vals.append(null_u)

    st = block_mean_se(cand_minus_null_pairs, block_ms=BLOCK_MS_PRIMARY)
    sup = st["n"]
    cand_mean = (sum(cand_supported_vals) / sup) if sup else None
    null_mean = (sum(null_mean_vals) / sup) if sup else None
    shift_means = [
        (per_shift_totals[k] / per_shift_counts[k])
        for k in range(len(shifts_4h))
        if per_shift_counts[k] > 0
    ]
    rank_pct = (
        sum(1 for sm in shift_means if cand_mean is not None and cand_mean > sm) / len(shift_means)
        if (shift_means and cand_mean is not None)
        else None
    )
    return {
        "clocks": len(rows),
        "supported": sup,
        "unsupported_cand": unsupported_cand,
        "shifts_used": len(shifts_4h),
        "cand_mean_usdt_per_clock": cand_mean,
        "null_mean_usdt_per_clock": null_mean,
        "lift_usdt_per_clock": st["mean"],
        "block_se_usdt": st["block_se"],
        "t_stat_block": st["t_stat"],
        "blocks_7d": st["blocks"],
        "null_shift_min_usdt": min(shift_means) if shift_means else None,
        "null_shift_median_usdt": _quantile_linear(shift_means, 0.50),
        "null_shift_max_usdt": max(shift_means) if shift_means else None,
        "cand_empirical_rank_vs_shifts": rank_pct,
    }


def compute_l2_lifts(
    rows: Sequence[MechClockRow],
    actions: Mapping[str, Mapping[int, int]],
    outcomes_by_cost: Mapping[str, Mapping[tuple[int, int, int], MechOutcome]],
    paths_by_cost: Mapping[str, MechPath],
) -> dict[str, Any]:
    """Compute L2 paired decision lift on BASE_PROXY and ADVERSE_PROXY (identical BASE decisions)."""
    cash_actions = {r.decision_ms: 0 for r in rows}
    oos_rows = [r for r in rows if r.year >= OOS_FOLD_YEARS[0]]

    out: dict[str, Any] = {}
    for spec in ARM_CATALOG:
        if spec.role == "PEER":
            continue
        eval_rows = oos_rows if spec.calibrated_oos_only else list(rows)
        arm_act = actions[spec.arm_id]
        peer_act = actions[spec.primary_peer] if spec.primary_peer else cash_actions
        sec_peer_act = actions[spec.secondary_peer] if spec.secondary_peer else None

        arm_res: dict[str, Any] = {
            "mechanism": spec.mechanism,
            "role": spec.role,
            "primary_peer": spec.primary_peer,
            "secondary_peer": spec.secondary_peer,
            "window": "OOS_2023_2026" if spec.calibrated_oos_only else "DEV_2022_2026",
            "by_cost": {},
        }
        for cost_name, outcomes in outcomes_by_cost.items():
            path = paths_by_cost[cost_name]
            per_h: dict[str, Any] = {}
            for h in HORIZONS_HOURS:
                hk = f"{h}H"
                entry: dict[str, Any] = {
                    "vs_primary_peer": paired_lift_vs_peer(
                        eval_rows, arm_act, peer_act, outcomes, h, path
                    ),
                    "vs_cash": paired_lift_vs_peer(
                        eval_rows, arm_act, cash_actions, outcomes, h, path
                    ),
                    "vs_activity_matched": paired_lift_vs_activity_matched(
                        eval_rows, arm_act, outcomes, h, path
                    ),
                }
                if sec_peer_act is not None:
                    entry["vs_secondary_peer"] = paired_lift_vs_peer(
                        eval_rows, arm_act, sec_peer_act, outcomes, h, path
                    )
                per_h[hk] = entry
            arm_res["by_cost"][cost_name] = per_h
        out[spec.arm_id] = arm_res
    return out


# ---------------------------------------------------------------------------
# L3 · Single-Slot Chronological Account Selection & Execution
# ---------------------------------------------------------------------------


def select_l3_account_specs(
    l2_results: Mapping[str, Any],
) -> list[tuple[str, int, str]]:
    """Select representative + positive/near-positive L2 mechanism + peer arms for L3 replay.

    Returns deduplicated ordered list of ``(arm_id, horizon_hours, selection_reason)``.
    """
    selected: dict[tuple[str, int], str] = {}

    def _add(arm_id: str, h: int, reason: str) -> None:
        key = (arm_id, h)
        if key not in selected:
            selected[key] = reason

    # 1) Always run the primary candidate + its closest peer for M1, M2, M3 at their best L2 horizon
    primary_pairs = (
        ("M1_COMP_BO_GV", "M1_PEER_UNCOND_BO"),
        ("M2_FADE_REJ", "M2_CONT_REJ"),
        ("M3_DISLOC_FADE", "M3_PEER_PRICE_FADE"),
        ("M3_PRICE_PLUS_BASIS", "M3_PEER_PRICE_FADE"),
    )
    for cand_id, peer_id in primary_pairs:
        base_by_h = l2_results[cand_id]["by_cost"]["BASE_PROXY"]
        # Pick best horizon by t_stat_block vs CASH (tie-break vs primary peer)
        best_h = max(
            HORIZONS_HOURS,
            key=lambda h: (
                base_by_h[f"{h}H"]["vs_cash"]["t_stat_block"]
                if base_by_h[f"{h}H"]["vs_cash"]["t_stat_block"] is not None
                else -999.0,
                base_by_h[f"{h}H"]["vs_primary_peer"]["t_stat_block"]
                if base_by_h[f"{h}H"]["vs_primary_peer"]["t_stat_block"] is not None
                else -999.0,
            ),
        )
        _add(cand_id, best_h, "primary_mechanism_best_horizon")
        _add(peer_id, best_h, f"paired_peer_for_{cand_id}")
        sec_peer = ARM_BY_ID[cand_id].secondary_peer
        if sec_peer is not None:
            _add(sec_peer, best_h, f"secondary_peer_for_{cand_id}")

    # 2) Also include any non-calibrated candidate/diagnostic arm x horizon approaching/clearing positive L2
    for arm_id, arm_data in l2_results.items():
        spec = ARM_BY_ID[arm_id]
        base_by_h = arm_data["by_cost"]["BASE_PROXY"]
        for h in HORIZONS_HOURS:
            hk = f"{h}H"
            tc = base_by_h[hk]["vs_cash"]["t_stat_block"]
            tp = base_by_h[hk]["vs_primary_peer"]["t_stat_block"]
            ta = base_by_h[hk]["vs_activity_matched"]["t_stat_block"]
            if (tc is not None and tc >= 0.75) or (
                tp is not None and tp >= 1.25 and tc is not None and tc > -0.25
            ) or (ta is not None and ta >= 1.25 and tc is not None and tc > 0.0):
                _add(arm_id, h, "l2_positive_or_approaching")
                if spec.primary_peer is not None:
                    _add(spec.primary_peer, h, f"paired_peer_for_{arm_id}")

    return [(arm_id, h, reason) for (arm_id, h), reason in selected.items()]


def run_l3_accounts_for_asset(
    index: Any,
    rows: Sequence[MechClockRow],
    actions: Mapping[str, Mapping[int, int]],
    l2_results: Mapping[str, Any],
    paths_by_cost: Mapping[str, MechPath],
) -> dict[str, Any]:
    """Run sequential single-slot chronological accounts under BASE_PROXY and ADVERSE_PROXY."""
    specs = select_l3_account_specs(l2_results)
    accounts: dict[str, Any] = {}
    oos_start = OOS_FOLD_STARTS_MS[0]

    for arm_id, h, reason in specs:
        arm_spec = ARM_BY_ID[arm_id]
        eval_start = oos_start if arm_spec.calibrated_oos_only else EVAL_START_MS
        run_key = f"{arm_id}@{h}H"
        base_acc = run_single_slot_account(
            index,
            rows,
            actions[arm_id],
            h,
            paths_by_cost["BASE_PROXY"],
            name=f"{run_key}:BASE_PROXY",
            eval_start_ms=eval_start,
        )
        adv_acc = run_single_slot_account(
            index,
            rows,
            actions[arm_id],
            h,
            paths_by_cost["ADVERSE_PROXY"],
            name=f"{run_key}:ADVERSE_PROXY",
            eval_start_ms=eval_start,
        )
        accounts[run_key] = {
            "arm_id": arm_id,
            "mechanism": arm_spec.mechanism,
            "role": arm_spec.role,
            "horizon_hours": h,
            "window": "OOS_2023_2026" if arm_spec.calibrated_oos_only else "DEV_2022_2026",
            "selection_reason": reason,
            "BASE_PROXY": base_acc,
            "ADVERSE_PROXY": adv_acc,
            "adverse_minus_base_return": adv_acc["net_return"] - base_acc["net_return"],
        }
    return accounts


# ---------------------------------------------------------------------------
# Objective Disposition Matrix (Keep-as-Standalone-Rule / Keep-as-H6-Feature / Drop)
# ---------------------------------------------------------------------------

PRIMARY_CANDIDATE_BY_MECH: dict[str, str] = {
    "M1": "M1_COMP_BO_GV",
    "M2": "M2_FADE_REJ",
    "M3": "M3_DISLOC_FADE",
}


def build_disposition_matrix(
    asset: str,
    l1: Mapping[str, Any],
    l2: Mapping[str, Any],
    l3: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Assign an objective Keep-as-Standalone-Rule / Keep-as-H6-Feature / Drop verdict per mech x horizon.

    Guards explicitly against activity-reduction bias (dropping trades from a negative peer
    without genuine per-trade separation or time-block ACTIVITY_MATCHED / rank-IC lift).
    """
    matrix: list[dict[str, Any]] = []
    for mech in ("M1", "M2", "M3"):
        cand_id = PRIMARY_CANDIDATE_BY_MECH[mech]
        for h in HORIZONS_HOURS:
            hk = f"{h}H"
            l1_cand = l1["by_arm"][cand_id]["by_horizon"][hk]
            l2_base = l2[cand_id]["by_cost"]["BASE_PROXY"][hk]
            l2_adv = l2[cand_id]["by_cost"]["ADVERSE_PROXY"][hk]
            diag = l1["mechanism_diagnostics"][mech][hk]

            t_cash = l2_base["vs_cash"]["t_stat_block"]
            t_peer = l2_base["vs_primary_peer"]["t_stat_block"]
            t_act = l2_base["vs_activity_matched"]["t_stat_block"]
            mean_u = l1_cand["mean_net_usdt"]
            lift_cash_adv = l2_adv["vs_cash"]["lift_usdt_per_clock"]
            lift_peer_adv = l2_adv["vs_primary_peer"]["lift_usdt_per_clock"]
            pos_yr_share = l1_cand["positive_year_share"] or 0.0

            l3_entry = l3.get(f"{cand_id}@{hk}")
            l3_base_ret = l3_entry["BASE_PROXY"]["net_return"] if l3_entry else None
            l3_adv_ret = l3_entry["ADVERSE_PROXY"]["net_return"] if l3_entry else None
            l3_be_bps = l3_entry["BASE_PROXY"]["incremental_break_even_bps"] if l3_entry else None

            ic_key = {
                "M1": "prior_comp_score_spearman_ic",
                "M2": "signed_rejection_score_spearman_ic",
                "M3": "neg_composite_z_spearman_ic",
            }[mech]
            ic_val = diag.get(ic_key)

            # Rule 1: Keep-as-Standalone-Rule (high bar: L2 + Adverse + L3 + yearly stability)
            standalone_ok = (
                t_cash is not None
                and t_cash >= 1.5
                and t_peer is not None
                and t_peer >= 1.0
                and t_act is not None
                and t_act >= 1.0
                and lift_cash_adv is not None
                and lift_cash_adv > 0.0
                and lift_peer_adv is not None
                and lift_peer_adv > 0.0
                and pos_yr_share >= 0.60
                and l3_base_ret is not None
                and l3_base_ret > 0.0
                and l3_adv_ret is not None
                and l3_adv_ret >= 0.0
            )

            # Rule 2: Keep-as-H6-Feature (mechanism-specific, immune to activity-reduction bias)
            feature_reasons: list[str] = []
            if mech == "M1":
                # Require genuine per-trade separation between compressed and non-compressed breakouts
                # (NOT merely trading fewer losing breakouts!) AND positive active expectancy.
                sep = diag.get("compressed_minus_noncompressed_usdt")
                if (
                    mean_u is not None
                    and mean_u > 0.0
                    and sep is not None
                    and sep > 0.0
                    and (
                        (t_act is not None and t_act >= 1.5)
                        or (t_cash is not None and t_cash >= 1.0)
                        or (sep >= 10.0 and l3_base_ret is not None and l3_base_ret > 0.0)
                    )
                ):
                    feature_reasons.append(
                        f"compressed-vs-noncompressed breakout separation {sep:+.2f}$/trade"
                    )
                    if t_act is not None and t_act >= 1.5:
                        feature_reasons.append(f"beats time-block ACTIVITY_MATCHED (t={t_act:+.2f})")
                    if l3_base_ret is not None and l3_base_ret > 0.0:
                        feature_reasons.append(
                            f"positive L3 ({l3_base_ret:.2%} Base / {_fmt_opt(l3_adv_ret)} Adv)"
                        )
            elif mech == "M2":
                # Same-clock fade vs continuation comparison; flag inverted/anti-fade signal ONLY
                # when both same-clock separation AND time-block ActMatch (or rank IC) are strong.
                t_fc = diag.get("fade_minus_continue_t_block")
                if t_fc is not None and t_fc >= 1.5 and (t_act is not None and t_act >= 1.0):
                    feature_reasons.append(
                        f"fade beats continuation on rejected extremes (t={t_fc:+.2f})"
                    )
                elif (
                    t_fc is not None
                    and t_fc <= -1.5
                    and (
                        (t_act is not None and t_act <= -1.5)
                        or (ic_val is not None and ic_val <= -0.025)
                    )
                ):
                    feature_reasons.append(
                        f"INVERTED (anti-fade / excursion-continuation bias): fade-vs-cont t={t_fc:+.2f}, "
                        f"ActMatch t={_fmt_opt(t_act)}, IC={_fmt_opt(ic_val)}"
                    )
            else:  # M3
                # M3_DISLOC_FADE vs M3_PEER_PRICE_FADE are matched-activity peers (~1250 vs ~1450);
                # require strong matched-peer lift PLUS genuine rank IC or time-block ActMatch lift.
                if (
                    t_peer is not None
                    and t_peer >= 1.5
                    and (lift_peer_adv is not None and lift_peer_adv > 0.0)
                    and (
                        (ic_val is not None and ic_val >= 0.025)
                        or (t_act is not None and t_act >= 1.5)
                    )
                ):
                    feature_reasons.append(
                        f"beats matched price-only peer (t={t_peer:+.2f}, Adv lift={lift_peer_adv:+.3f}$/clk)"
                    )
                    if ic_val is not None and ic_val >= 0.025:
                        feature_reasons.append(f"positive rank IC={ic_val:+.4f}")
                    if t_act is not None and t_act >= 1.5:
                        feature_reasons.append(f"beats time-block ACTIVITY_MATCHED (t={t_act:+.2f})")

            if standalone_ok:
                verdict = "Keep-as-Standalone-Rule"
                rationale = (
                    f"Positive L2 vs CASH (t={t_cash:.2f}), Peer (t={t_peer:.2f}), "
                    f"ACTIVITY_MATCHED (t={t_act:.2f}), survives ADVERSE_PROXY & L3 "
                    f"(ret={l3_base_ret:.2%}, adv={l3_adv_ret:.2%}, pos_yrs={pos_yr_share:.0%})."
                )
            elif feature_reasons:
                verdict = "Keep-as-H6-Feature"
                rationale = (
                    "Fails standalone rule bar, but retains reusable H6 context value via "
                    + "; ".join(feature_reasons)
                    + "."
                )
            else:
                verdict = "Drop"
                rationale = (
                    f"No durable standalone or activity-controlled conditional lift "
                    f"(vs CASH t={_fmt_opt(t_cash)}, vs Peer t={_fmt_opt(t_peer)}, "
                    f"vs ActMatch t={_fmt_opt(t_act)}, IC={_fmt_opt(ic_val)}, "
                    f"pos_yrs={pos_yr_share:.0%})."
                )

            matrix.append(
                {
                    "asset": asset,
                    "mechanism": mech,
                    "primary_arm": cand_id,
                    "horizon": hk,
                    "verdict": verdict,
                    "rationale": rationale,
                    "metrics": {
                        "active_supported": l1_cand["supported"],
                        "mean_net_usdt": mean_u,
                        "mean_net_r": l1_cand["mean_net_r"],
                        "t_vs_cash_base": t_cash,
                        "t_vs_peer_base": t_peer,
                        "t_vs_activity_matched_base": t_act,
                        "lift_vs_cash_adverse": lift_cash_adv,
                        "lift_vs_peer_adverse": lift_peer_adv,
                        "spearman_ic": ic_val,
                        "positive_year_share": pos_yr_share,
                        "l3_base_net_return": l3_base_ret,
                        "l3_adverse_net_return": l3_adv_ret,
                        "l3_base_break_even_bps": l3_be_bps,
                    },
                }
            )
    return matrix


def _fmt_opt(v: float | None) -> str:
    return "None" if v is None else f"{v:+.3f}"


def evaluate_asset_mechanism_screens(
    asset: str,
    rows: Sequence[MechClockRow],
    outcomes_by_cost: Mapping[str, Mapping[tuple[int, int, int], MechOutcome]],
    paths_by_cost: Mapping[str, MechPath],
    *,
    tape_index: Any,
    equivalence_checks: Mapping[str, Any],
    feature_meta: Mapping[str, Any],
) -> dict[str, Any]:
    """Run complete L1 + L2 + L3 evaluation and disposition matrix for one asset."""
    if not rows:
        raise ResearchError(f"Empty clock rows for {asset}")
    actions, calibration_log = generate_mechanism_actions(rows)
    l1 = compute_l1_information(
        rows, actions, outcomes_by_cost["BASE_PROXY"], paths_by_cost["BASE_PROXY"]
    )
    l2 = compute_l2_lifts(rows, actions, outcomes_by_cost, paths_by_cost)
    l3 = run_l3_accounts_for_asset(tape_index, rows, actions, l2, paths_by_cost)
    disposition = build_disposition_matrix(asset, l1, l2, l3)
    return {
        "asset": asset,
        "feature_meta": dict(feature_meta),
        "equivalence_verification": dict(equivalence_checks),
        "calibration_log": calibration_log,
        "L1": l1,
        "L2": l2,
        "L3": l3,
        "disposition_matrix": disposition,
    }
