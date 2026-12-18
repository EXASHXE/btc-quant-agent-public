"""Stage 4A Rule Alpha L3 Statistical Evaluation, AC-01..03 Closures, and C2 Frontier/Compounding.

Implements PKG-R22-L3-RULE-C2 over the Sol-light-QA-accepted unified 5m engine
(``feat/r22-ac-engine-20261218 @ d8d9c4a``) with ZERO edits to ``s2_v22_a2_engine.py`` or
``0dab1f0`` ``exec_lab`` core:
  - AC-01: Explicit effective SOL exit policy label (``SOL_X3_PROT@72H``) everywhere.
  - AC-02: Strictly mechanical expanding-year forward selection (2023 warm-up -> 2024/2025/2026_stub
           forward; never uses a fold to choose its own policy) and M_v21 trial ledger from 10.
  - AC-03: D2 flatten safety + adverse intrabar-mark sensitivity separate from 5m-close triggers,
           with explicit drawdown and peak/mean gross leverage attribution.
  - Rule Alpha L3: P, O, AGG+Batch, ALPHA-01 (CLK_R_ANY_HI_UNI125 / CLK_R_MEAN + CONST_SYNC_*),
    ALPHA-04 (E t+5m), ALPHA-01 + ALPHA-04 joint, mechanical forward selectors, and ALPHA-02
    (Xfast 2x5m standalone & + ALPHA-04) final retirement diagnostic.
  - C2: D0/D1/D2 x {3.5%, 6.0%, 8.0%, 10.0%} x {5m_close, intrabar_mark} paired against
    past-calibrated constant lower exposure controls, plus 500/800/1,000/10,000 USDT compounding
    with BTC 100 USDT min-notional sensitivity.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from decimal import Decimal
from types import MappingProxyType
from typing import Any

import numpy as np

from .._common import ZERO, D, ResearchError, exact
from .exec_lab.filters import (
    HISTORICAL_FILTER_SCHEDULES,
    EffectiveFilterSpec,
    FilterSchedule,
)
from .s2_v15_exec_kernel import L3Signal
from .s2_v15_exec_tape import Tape5m
from .s2_v15_risk_reval_contracts import peak_rss_mib
from .s2_v15_short72_contracts import COSTS
from .s2_v22_a2_callbacks import (
    ClockLevelRRiskPolicy,
    ClockRFoldParams,
    RejectionConfirmEntryPolicy,
    Xfast2x5mExitPolicy,
    fit_clock_r_causal_folds,
)
from .s2_v22_a2_engine import (
    DAILY_LOSS_FRONTIER,
    RISK_TIERS,
    DailyLossConfig,
    DeferredConfirmContext,
    EntryContext,
    EntryDirective,
    PolicyCallbacks,
    RiskContext,
    UnifiedEngineConfig,
    UnifiedReplayResult,
    run_unified_replay,
)
from .s2_v22_b_stats import (
    ALL_PERIODS,
    FOLD_2024_START_MS,
    FORWARD_PERIODS,
    period_of_ms,
)
from .s2_v22_l3_stats import (
    EFFECTIVE_PORTFOLIO_EXIT_MAP,
    EFFECTIVE_SOL_EXIT_LABEL,
    L3TrialLedger,
    evaluate_l3_simultaneous_mbb,
    evaluate_rule_alpha_gates,
    score_unified_l3,
    top_decile_tail_retention,
)

BASE, ADV = COSTS
_ONE = D("1")
COMPOUNDING_BALANCES: tuple[Decimal, ...] = (D("500"), D("800"), D("1000"), D("10000"))

_WORKER_SHARED: dict[str, Any] = {}


# ---------------------------------------------------------------------------
# Filter Schedule Builder (BTC 100 USDT Min-Notional Sensitivity)
# ---------------------------------------------------------------------------


def make_btc_min_notional_100_schedules() -> Mapping[str, FilterSchedule]:
    """Return effective filter schedules identical to HISTORICAL except BTC min_notional=100 USDT."""
    out: dict[str, FilterSchedule] = {}
    for sym, sched in HISTORICAL_FILTER_SCHEDULES.items():
        if sym != "BTCUSDT":
            out[sym] = sched
            continue
        new_entries: list[EffectiveFilterSpec] = []
        for ent in sched.entries:
            new_entries.append(
                replace(
                    ent,
                    min_notional=D("100"),
                    filter_version=f"{ent.filter_version}:sens_minn100",
                    source_note=f"{ent.source_note} [C2 BTC 100 USDT min-notional sensitivity]",
                )
            )
        out[sym] = FilterSchedule(sym, tuple(new_entries))
    return MappingProxyType(out)


# ---------------------------------------------------------------------------
# AC-02 Mechanical Expanding-Year Forward Policies (Zero Same-Fold Leakage)
# ---------------------------------------------------------------------------


@dataclass
class MechanicalForwardRiskPolicy:
    """RiskPolicy that dispatches per-fold Clock-Level R variant selected strictly on prior folds."""

    fold_choice: Mapping[str, str]  # fold_name -> "P" | "CLK_R_ANY_HI_UNI125" | "CLK_R_MEAN"
    fold_params: Mapping[str, ClockRFoldParams]
    warmup_end_ms: int = FOLD_2024_START_MS

    def __post_init__(self) -> None:
        self._delegates: dict[str, ClockLevelRRiskPolicy] = {}
        for mode in ("CLK_R_ANY_HI_UNI125", "CLK_R_MEAN"):
            self._delegates[mode] = ClockLevelRRiskPolicy(
                mode=mode,  # type: ignore[arg-type]
                fold_params=self.fold_params,
                warmup_end_ms=self.warmup_end_ms,
            )

    @exact
    def adjust_batch_targets(
        self,
        ctx: RiskContext,
        base_targets: dict[str, Decimal],
    ) -> dict[str, Decimal]:
        if ctx.now_ms < self.warmup_end_ms:
            return base_targets
        per = period_of_ms(ctx.now_ms)
        choice = self.fold_choice.get(per, "P")
        if choice == "P":
            return base_targets
        if choice not in self._delegates:
            raise ResearchError(f"Unsupported mechanical forward risk choice: {choice!r}")
        return self._delegates[choice].adjust_batch_targets(ctx, base_targets)


@dataclass
class MechanicalForwardEntryPolicy:
    """EntryPolicy that activates ALPHA-04 E per year strictly according to prior-year selection."""

    period_use_e: Mapping[str, bool]

    def __post_init__(self) -> None:
        self._e_pol = RejectionConfirmEntryPolicy()

    @exact
    def on_clock(self, ctx: EntryContext) -> EntryDirective:
        per = period_of_ms(ctx.now_ms)
        if not self.period_use_e.get(per, False):
            return EntryDirective(action="ADMIT", reason="MECH_FWD_E_OFF")
        return self._e_pol.on_clock(ctx)

    @exact
    def on_deferred_confirm(self, ctx: DeferredConfirmContext) -> EntryDirective:
        return self._e_pol.on_deferred_confirm(ctx)


@dataclass
class PastCalibratedScaleRiskPolicy:
    """C2 matched-exposure control: scales base risk targets by prior-calibrated capital-time ratio."""

    period_scale: Mapping[str, Decimal]

    @exact
    def adjust_batch_targets(
        self,
        ctx: RiskContext,
        base_targets: dict[str, Decimal],
    ) -> dict[str, Decimal]:
        per = period_of_ms(ctx.now_ms)
        scale = self.period_scale.get(per, _ONE)
        if scale >= _ONE:
            return base_targets
        return {a: target * scale for a, target in base_targets.items()}


def select_mechanical_forward_schedule(
    arm_daily: Mapping[str, dict[str, Any]],
) -> dict[str, Any]:
    """AC-02: Mechanically select per-fold Clock-Level R variant & ALPHA-04 E strictly from prior folds.

    Rules (frozen before reading evaluation folds):
      - ALPHA-01 variant (active 2024/2025/2026_stub; 2023 warm-up = P):
        * 2024: prespecified primary probe ``CLK_R_ANY_HI_UNI125`` (no prior forward fold exists).
        * 2025: compare ``CLK_R_ANY_HI_UNI125`` and ``CLK_R_MEAN`` strictly on 2024 ADV log-NAV
                delta vs BOTH ``P`` and matching ``CONST_SYNC_*``; pick best if strictly > 0 vs both,
                else ``P``.
        * 2026_stub: same rule strictly on cumulative 2024+2025 ADV log-NAV delta.
      - ALPHA-04 E (full 2023-2026 support):
        * 2023: warm-up default OFF (``P``).
        * For each forward year y in (2024, 2025, 2026_stub): enable E iff strictly prior years
          (< y) cumulative ADV log-NAV delta(``ALPHA_04_E`` - ``P``) > 0.
    """
    dates = arm_daily["P"]["dates"]
    periods = arm_daily["P"]["periods"]

    def _cum_log(arm_name: str, allowed_pers: tuple[str, ...]) -> float:
        lr = arm_daily[arm_name]["log_returns"]
        return float(sum(float(v) for v, p in zip(lr, periods, strict=True) if p in allowed_pers))

    # 1. Mechanical ALPHA-01 variant selection
    alpha01_choice: dict[str, str] = {"2023": "P"}
    alpha01_audit: dict[str, Any] = {
        "2023": {"prior_folds": [], "selected": "P", "reason": "WARMUP_FALLBACK_P"},
    }
    for fold_name, prior_pers in (
        ("2024", ()),
        ("2025", ("2024",)),
        ("2026_stub", ("2024", "2025")),
    ):
        if not prior_pers:
            alpha01_choice[fold_name] = "CLK_R_ANY_HI_UNI125"
            alpha01_audit[fold_name] = {
                "prior_folds": [],
                "selected": "CLK_R_ANY_HI_UNI125",
                "reason": "PRESPECIFIED_FIRST_FORWARD_PROBE_B3",
            }
            continue
        p_log = _cum_log("P", prior_pers)
        cand_scores: dict[str, dict[str, float]] = {}
        eligible: list[tuple[float, str]] = []
        for mode, ctrl in (
            ("CLK_R_ANY_HI_UNI125", "CONST_SYNC_ANY_HI"),
            ("CLK_R_MEAN", "CONST_SYNC_MEAN"),
        ):
            m_log = _cum_log(mode, prior_pers)
            c_log = _cum_log(ctrl, prior_pers)
            d_p = m_log - p_log
            d_c = m_log - c_log
            cand_scores[mode] = {"delta_vs_P": d_p, "delta_vs_const_sync": d_c}
            if d_p > 1e-12 and d_c > 1e-12:
                eligible.append((d_c, mode))
        if eligible:
            eligible.sort(reverse=True)
            chosen = eligible[0][1]
            reason = "PRIOR_FORWARD_POSITIVE_VS_P_AND_CONST_SYNC"
        else:
            chosen = "P"
            reason = "NO_PRIOR_FORWARD_POSITIVE_FALLBACK_P"
        alpha01_choice[fold_name] = chosen
        alpha01_audit[fold_name] = {
            "prior_folds": list(prior_pers),
            "candidate_prior_scores": cand_scores,
            "selected": chosen,
            "reason": reason,
        }

    # 2. Mechanical ALPHA-04 E selection (uses prior completed years strictly < fold)
    e_choice: dict[str, bool] = {"2023": False}
    e_audit: dict[str, Any] = {
        "2023": {"prior_folds": [], "use_e": False, "reason": "WARMUP_BASELINE_P"},
    }
    for fold_name, prior_pers in (
        ("2024", ("2023",)),
        ("2025", ("2023", "2024")),
        ("2026_stub", ("2023", "2024", "2025")),
    ):
        d_e = _cum_log("ALPHA_04_E", prior_pers) - _cum_log("P", prior_pers)
        use_e = bool(d_e > 1e-12)
        e_choice[fold_name] = use_e
        e_audit[fold_name] = {
            "prior_folds": list(prior_pers),
            "prior_delta_log_vs_P": d_e,
            "use_e": use_e,
            "reason": "PRIOR_POSITIVE_VS_P" if use_e else "PRIOR_NONPOSITIVE_FALLBACK_P",
        }

    return {
        "dates_checked": len(dates),
        "alpha01_fold_choice": alpha01_choice,
        "alpha01_fold_audit": alpha01_audit,
        "alpha04_period_use_e": e_choice,
        "alpha04_period_audit": e_audit,
    }


# ---------------------------------------------------------------------------
# Callback Factory for Rule Alpha Arms
# ---------------------------------------------------------------------------


def build_rule_arm_config_and_callbacks(
    arm_id: str,
    *,
    adverse: bool,
    fold_params: Mapping[str, ClockRFoldParams],
    mech_schedule: Mapping[str, Any] | None = None,
) -> tuple[UnifiedEngineConfig, PolicyCallbacks, dict[str, Any]]:
    """Construct exact UnifiedEngineConfig + PolicyCallbacks for any Rule Alpha L3 arm."""
    tier_key = "P"
    if arm_id in ("O", "AGG+Batch"):
        tier_key = arm_id
    cfg = UnifiedEngineConfig(tier=RISK_TIERS[tier_key], adverse=adverse)
    meta: dict[str, Any] = {"arm_id": arm_id, "tier": tier_key, "adverse": adverse}

    if arm_id in ("P", "O", "AGG+Batch"):
        return cfg, PolicyCallbacks(), meta

    if arm_id in ("CLK_R_ANY_HI_UNI125", "CLK_R_MEAN", "CONST_SYNC_ANY_HI", "CONST_SYNC_MEAN"):
        rpol = ClockLevelRRiskPolicy(mode=arm_id, fold_params=fold_params)  # type: ignore[arg-type]
        return cfg, PolicyCallbacks(risk=rpol), meta

    if arm_id == "ALPHA_04_E":
        epol = RejectionConfirmEntryPolicy()
        return cfg, PolicyCallbacks(entry=epol), meta

    if arm_id == "ALPHA_01_ANY_HI_PLUS_04":
        rpol = ClockLevelRRiskPolicy(mode="CLK_R_ANY_HI_UNI125", fold_params=fold_params)
        epol = RejectionConfirmEntryPolicy()
        return cfg, PolicyCallbacks(entry=epol, risk=rpol), meta

    if arm_id == "ALPHA_01_MEAN_PLUS_04":
        rpol = ClockLevelRRiskPolicy(mode="CLK_R_MEAN", fold_params=fold_params)
        epol = RejectionConfirmEntryPolicy()
        return cfg, PolicyCallbacks(entry=epol, risk=rpol), meta

    if arm_id == "CONST_SYNC_ANY_HI_PLUS_04":
        rpol = ClockLevelRRiskPolicy(mode="CONST_SYNC_ANY_HI", fold_params=fold_params)
        epol = RejectionConfirmEntryPolicy()
        return cfg, PolicyCallbacks(entry=epol, risk=rpol), meta

    if arm_id == "ALPHA_02_XFAST":
        xpol = Xfast2x5mExitPolicy()
        return cfg, PolicyCallbacks(exit=xpol), meta

    if arm_id == "ALPHA_02_XFAST_PLUS_04":
        epol = RejectionConfirmEntryPolicy()
        xpol = Xfast2x5mExitPolicy()
        return cfg, PolicyCallbacks(entry=epol, exit=xpol), meta

    if arm_id == "MECH_FWD_ALPHA01":
        if mech_schedule is None:
            raise ResearchError("MECH_FWD_ALPHA01 requires mech_schedule")
        rpol_m = MechanicalForwardRiskPolicy(
            fold_choice=mech_schedule["alpha01_fold_choice"],
            fold_params=fold_params,
        )
        return cfg, PolicyCallbacks(risk=rpol_m), meta

    if arm_id == "MECH_FWD_RULE_JOINT":
        if mech_schedule is None:
            raise ResearchError("MECH_FWD_RULE_JOINT requires mech_schedule")
        rpol_m = MechanicalForwardRiskPolicy(
            fold_choice=mech_schedule["alpha01_fold_choice"],
            fold_params=fold_params,
        )
        epol_m = MechanicalForwardEntryPolicy(
            period_use_e=mech_schedule["alpha04_period_use_e"],
        )
        return cfg, PolicyCallbacks(entry=epol_m, risk=rpol_m), meta

    raise ResearchError(f"Unknown rule L3 arm_id: {arm_id!r}")


# ---------------------------------------------------------------------------
# Compact Worker Payloads (Zero Heavy Pickling, Fork-COW Shared Tapes)
# ---------------------------------------------------------------------------


def _origin_r_map(res: UnifiedReplayResult) -> dict[tuple[int, str], float]:
    out: dict[tuple[int, str], float] = {}
    for tr in res.trades:
        if not tr.episode.filled:
            continue
        denom = float(tr.committed)
        if denom > 0.0:
            out[(int(tr.episode.decision_ms), str(tr.episode.asset))] = (
                float(tr.episode.net_usdt) / denom
            )
    return out


def _origin_pnl_map(res: UnifiedReplayResult) -> dict[tuple[int, str], float]:
    out: dict[tuple[int, str], float] = {}
    for tr in res.trades:
        if not tr.episode.filled:
            continue
        out[(int(tr.episode.decision_ms), str(tr.episode.asset))] = float(tr.episode.net_usdt)
    return out


def _period_risk_time_map(res: UnifiedReplayResult) -> dict[str, float]:
    out: dict[str, float] = {p: 0.0 for p in ALL_PERIODS}
    for tr in res.trades:
        if not tr.episode.filled:
            continue
        per = period_of_ms(int(tr.episode.decision_ms))
        nav_f = float(tr.ticket.nav)
        if nav_f > 0.0:
            hold_ms = max(0, int(tr.episode.resolution_ms) - int(tr.episode.decision_ms))
            out[per] = out.get(per, 0.0) + (float(tr.committed) / nav_f) * hold_ms
    return out


def _rule_arm_worker(task: tuple[str, bool, Mapping[str, Any] | None]) -> tuple[str, str, dict[str, Any], float]:
    arm_id, adverse, mech_schedule = task
    tapes: dict[str, Tape5m] = _WORKER_SHARED["tapes"]
    p_sigs: dict[str, list[L3Signal]] = _WORKER_SHARED["p_sigs"]
    fold_params: dict[str, ClockRFoldParams] = _WORKER_SHARED["fold_params"]
    cost_label = ADV if adverse else BASE

    cfg, cbs, _ = build_rule_arm_config_and_callbacks(
        arm_id, adverse=adverse, fold_params=fold_params, mech_schedule=mech_schedule
    )
    res = run_unified_replay(tapes, p_sigs, cfg, callbacks=cbs)
    summary, _curves, daily = score_unified_l3(
        res, tapes, cfg.tier.spec, arm_id=arm_id, cost_profile=cost_label
    )

    cb_diag: dict[str, Any] = {}
    if cbs.entry is not None and hasattr(cbs.entry, "summary"):
        cb_diag["entry"] = cbs.entry.summary()
    if cbs.risk is not None and hasattr(cbs.risk, "summary"):
        cb_diag["risk"] = cbs.risk.summary()
    if cbs.exit is not None and hasattr(cbs.exit, "summary"):
        cb_diag["exit"] = cbs.exit.summary()

    payload = {
        "summary": summary,
        "daily": {
            "dates": daily["dates"],
            "periods": daily["periods"],
            "log_returns": daily["log_returns"].tolist(),
            "daily_returns": daily["daily_returns"].tolist(),
            "navs": daily["navs"].tolist(),
        },
        "origin_r_map": _origin_r_map(res),
        "callback_diag": cb_diag,
    }
    return arm_id, cost_label, payload, peak_rss_mib()


def _tail_retention_from_maps(
    parent_map: Mapping[tuple[int, str], float],
    arm_map: Mapping[tuple[int, str], float],
    all_keys: Sequence[tuple[int, str]],
    *,
    min_origin_ms: int | None = None,
) -> dict[str, Any]:
    keys = [k for k in all_keys if (min_origin_ms is None or k[0] >= min_origin_ms)]
    rp = np.asarray([parent_map.get(k, 0.0) for k in keys], dtype=np.float64)
    ra = np.asarray([arm_map.get(k, 0.0) for k in keys], dtype=np.float64)
    return top_decile_tail_retention(rp, ra)


# ---------------------------------------------------------------------------
# Part 1: Rule Alphas L3 Formal Statistical Study + AC-02 Mechanical Selector
# ---------------------------------------------------------------------------


RULE_CORE_ARMS: tuple[str, ...] = (
    "P",
    "O",
    "AGG+Batch",
    "CLK_R_ANY_HI_UNI125",
    "CLK_R_MEAN",
    "CONST_SYNC_ANY_HI",
    "CONST_SYNC_MEAN",
    "ALPHA_04_E",
    "ALPHA_01_ANY_HI_PLUS_04",
    "ALPHA_01_MEAN_PLUS_04",
    "CONST_SYNC_ANY_HI_PLUS_04",
    "ALPHA_02_XFAST",
    "ALPHA_02_XFAST_PLUS_04",
)


def run_rule_alphas_l3(
    tapes: dict[str, Tape5m],
    p_sigs: dict[str, list[L3Signal]],
    ledger: L3TrialLedger,
    *,
    max_workers: int = 4,
) -> tuple[dict[str, Any], float]:
    """Run all Stage 4A Rule Alpha L3 arms (ADV + BASE), AC-02 mechanical selector, MBB & verdicts."""
    import multiprocessing as mp

    fold_params = fit_clock_r_causal_folds(tapes, p_sigs)
    all_origin_keys = sorted(
        (int(sig.decision_ms), asset) for asset, sigs in p_sigs.items() for sig in sigs
    )

    _WORKER_SHARED.clear()
    _WORKER_SHARED["tapes"] = tapes
    _WORKER_SHARED["p_sigs"] = p_sigs
    _WORKER_SHARED["fold_params"] = fold_params

    # Phase 1: run core arms across ADV & BASE in parallel
    tasks_1: list[tuple[str, bool, Mapping[str, Any] | None]] = [
        (arm, adv, None) for arm in RULE_CORE_ARMS for adv in (True, False)
    ]
    arm_data: dict[str, dict[str, dict[str, Any]]] = {a: {} for a in RULE_CORE_ARMS}
    max_rss = peak_rss_mib()
    ctx = mp.get_context("fork")
    with ProcessPoolExecutor(max_workers=max_workers, mp_context=ctx) as ex:
        for arm_id, cost_label, payload, rss in ex.map(_rule_arm_worker, tasks_1):
            arm_data[arm_id][cost_label] = payload
            max_rss = max(max_rss, rss)

    # Phase 2: AC-02 mechanical expanding-year forward selection strictly from prior folds
    adv_daily_for_sel = {
        a: {
            "dates": arm_data[a][ADV]["daily"]["dates"],
            "periods": arm_data[a][ADV]["daily"]["periods"],
            "log_returns": np.asarray(arm_data[a][ADV]["daily"]["log_returns"], dtype=np.float64),
        }
        for a in (
            "P",
            "CLK_R_ANY_HI_UNI125",
            "CLK_R_MEAN",
            "CONST_SYNC_ANY_HI",
            "CONST_SYNC_MEAN",
            "ALPHA_04_E",
        )
    }
    mech_schedule = select_mechanical_forward_schedule(adv_daily_for_sel)

    mech_arms = ("MECH_FWD_ALPHA01", "MECH_FWD_RULE_JOINT")
    for a in mech_arms:
        arm_data[a] = {}
    tasks_2 = [(arm, adv, mech_schedule) for arm in mech_arms for adv in (True, False)]
    with ProcessPoolExecutor(max_workers=max_workers, mp_context=ctx) as ex:
        for arm_id, cost_label, payload, rss in ex.map(_rule_arm_worker, tasks_2):
            arm_data[arm_id][cost_label] = payload
            max_rss = max(max_rss, rss)

    all_arms = (*RULE_CORE_ARMS, *mech_arms)
    dates = arm_data["P"][ADV]["daily"]["dates"]

    def _lr(arm: str, cost: str = ADV) -> np.ndarray:
        return np.asarray(arm_data[arm][cost]["daily"]["log_returns"], dtype=np.float64)

    def _exp_ratio(arm: str, ref: str = "P", cost: str = ADV) -> float:
        a_exp = float(arm_data[arm][cost]["summary"]["leverage_exposure"]["mean_risk_exposure_time"])
        r_exp = float(arm_data[ref][cost]["summary"]["leverage_exposure"]["mean_risk_exposure_time"])
        if a_exp <= 1e-12:
            return 1.0
        return float(r_exp / a_exp)

    # Build paired daily log-NAV deltas (raw + exposure-matched)
    # 1) Full-DEV window (2023-2026_stub) selectable contrasts
    full_deltas: dict[str, np.ndarray] = {
        "ALPHA_04_E_vs_P": _lr("ALPHA_04_E") - _lr("P"),
        "ALPHA_04_E_exp_vs_P": _lr("ALPHA_04_E") * _exp_ratio("ALPHA_04_E") - _lr("P"),
        "ALPHA_02_XFAST_vs_P": _lr("ALPHA_02_XFAST") - _lr("P"),
        "ALPHA_02_XFAST_PLUS_04_vs_P": _lr("ALPHA_02_XFAST_PLUS_04") - _lr("P"),
        "ALPHA_02_XFAST_PLUS_04_vs_04": _lr("ALPHA_02_XFAST_PLUS_04") - _lr("ALPHA_04_E"),
        "O_vs_P": _lr("O") - _lr("P"),
        "AGG_BATCH_vs_P": _lr("AGG+Batch") - _lr("P"),
        "ALPHA_01_ANY_HI_vs_P_full": _lr("CLK_R_ANY_HI_UNI125") - _lr("P"),
        "ALPHA_01_MEAN_vs_P_full": _lr("CLK_R_MEAN") - _lr("P"),
        "ALPHA_01_ANY_HI_PLUS_04_vs_P_full": _lr("ALPHA_01_ANY_HI_PLUS_04") - _lr("P"),
        "ALPHA_01_MEAN_PLUS_04_vs_P_full": _lr("ALPHA_01_MEAN_PLUS_04") - _lr("P"),
        "MECH_FWD_ALPHA01_vs_P_full": _lr("MECH_FWD_ALPHA01") - _lr("P"),
        "MECH_FWD_RULE_JOINT_vs_P_full": _lr("MECH_FWD_RULE_JOINT") - _lr("P"),
    }
    full_selectable = (
        "ALPHA_04_E_vs_P",
        "ALPHA_01_ANY_HI_vs_P_full",
        "ALPHA_01_MEAN_vs_P_full",
        "ALPHA_01_ANY_HI_PLUS_04_vs_P_full",
        "ALPHA_01_MEAN_PLUS_04_vs_P_full",
        "MECH_FWD_ALPHA01_vs_P_full",
        "MECH_FWD_RULE_JOINT_vs_P_full",
    )
    mbb_full = evaluate_l3_simultaneous_mbb(
        full_deltas, dates, periods_subset=ALL_PERIODS, selectable_names=full_selectable
    )

    # 2) Forward window (2024-2026_stub, active window for ALPHA-01 after 2023 warm-up)
    fwd_deltas: dict[str, np.ndarray] = {
        "CLK_R_ANY_HI_vs_P": _lr("CLK_R_ANY_HI_UNI125") - _lr("P"),
        "CLK_R_ANY_HI_vs_CONST": _lr("CLK_R_ANY_HI_UNI125") - _lr("CONST_SYNC_ANY_HI"),
        "CLK_R_ANY_HI_exp_vs_P": _lr("CLK_R_ANY_HI_UNI125") * _exp_ratio("CLK_R_ANY_HI_UNI125") - _lr("P"),
        "CLK_R_MEAN_vs_P": _lr("CLK_R_MEAN") - _lr("P"),
        "CLK_R_MEAN_vs_CONST": _lr("CLK_R_MEAN") - _lr("CONST_SYNC_MEAN"),
        "CLK_R_MEAN_exp_vs_P": _lr("CLK_R_MEAN") * _exp_ratio("CLK_R_MEAN") - _lr("P"),
        "ALPHA_04_E_vs_P_fwd": _lr("ALPHA_04_E") - _lr("P"),
        "ALPHA_01_ANY_HI_PLUS_04_vs_P": _lr("ALPHA_01_ANY_HI_PLUS_04") - _lr("P"),
        "ALPHA_01_ANY_HI_PLUS_04_vs_CONST": _lr("ALPHA_01_ANY_HI_PLUS_04") - _lr("CONST_SYNC_ANY_HI_PLUS_04"),
        "ALPHA_01_ANY_HI_PLUS_04_vs_04": _lr("ALPHA_01_ANY_HI_PLUS_04") - _lr("ALPHA_04_E"),
        "ALPHA_01_ANY_HI_PLUS_04_exp_vs_P": (
            _lr("ALPHA_01_ANY_HI_PLUS_04") * _exp_ratio("ALPHA_01_ANY_HI_PLUS_04") - _lr("P")
        ),
        "ALPHA_01_MEAN_PLUS_04_vs_P": _lr("ALPHA_01_MEAN_PLUS_04") - _lr("P"),
        "ALPHA_01_MEAN_PLUS_04_vs_CONST": _lr("ALPHA_01_MEAN_PLUS_04") - _lr("CONST_SYNC_MEAN"),
        "ALPHA_01_MEAN_PLUS_04_exp_vs_P": (
            _lr("ALPHA_01_MEAN_PLUS_04") * _exp_ratio("ALPHA_01_MEAN_PLUS_04") - _lr("P")
        ),
        "MECH_FWD_ALPHA01_vs_P": _lr("MECH_FWD_ALPHA01") - _lr("P"),
        "MECH_FWD_ALPHA01_vs_CONST": _lr("MECH_FWD_ALPHA01") - _lr("CONST_SYNC_ANY_HI"),
        "MECH_FWD_ALPHA01_exp_vs_P": _lr("MECH_FWD_ALPHA01") * _exp_ratio("MECH_FWD_ALPHA01") - _lr("P"),
        "MECH_FWD_RULE_JOINT_vs_P": _lr("MECH_FWD_RULE_JOINT") - _lr("P"),
        "MECH_FWD_RULE_JOINT_vs_CONST": _lr("MECH_FWD_RULE_JOINT") - _lr("CONST_SYNC_ANY_HI_PLUS_04"),
        "MECH_FWD_RULE_JOINT_exp_vs_P": (
            _lr("MECH_FWD_RULE_JOINT") * _exp_ratio("MECH_FWD_RULE_JOINT") - _lr("P")
        ),
    }
    fwd_selectable = (
        "CLK_R_ANY_HI_vs_P",
        "CLK_R_ANY_HI_vs_CONST",
        "CLK_R_MEAN_vs_P",
        "CLK_R_MEAN_vs_CONST",
        "ALPHA_04_E_vs_P_fwd",
        "ALPHA_01_ANY_HI_PLUS_04_vs_P",
        "ALPHA_01_ANY_HI_PLUS_04_vs_CONST",
        "ALPHA_01_MEAN_PLUS_04_vs_P",
        "MECH_FWD_ALPHA01_vs_P",
        "MECH_FWD_RULE_JOINT_vs_P",
    )
    mbb_fwd = evaluate_l3_simultaneous_mbb(
        fwd_deltas, dates, periods_subset=FORWARD_PERIODS, selectable_names=fwd_selectable
    )

    # Top-10% right-tail retention vs P
    p_rmap = arm_data["P"][ADV]["origin_r_map"]
    tail_full = {
        arm: _tail_retention_from_maps(p_rmap, arm_data[arm][ADV]["origin_r_map"], all_origin_keys)
        for arm in all_arms
        if arm != "P"
    }
    tail_fwd = {
        arm: _tail_retention_from_maps(
            p_rmap,
            arm_data[arm][ADV]["origin_r_map"],
            all_origin_keys,
            min_origin_ms=FOLD_2024_START_MS,
        )
        for arm in all_arms
        if arm != "P"
    }

    # Formal Gate Verdicts per candidate arm
    verdicts: dict[str, dict[str, Any]] = {}
    verdicts["CLK_R_ANY_HI_UNI125"] = evaluate_rule_alpha_gates(
        arm_id="CLK_R_ANY_HI_UNI125",
        adv_arm=arm_data["CLK_R_ANY_HI_UNI125"][ADV]["summary"],
        adv_parent=arm_data["P"][ADV]["summary"],
        base_arm=arm_data["CLK_R_ANY_HI_UNI125"][BASE]["summary"],
        base_parent=arm_data["P"][BASE]["summary"],
        mbb_vs_p=mbb_fwd,
        contrast_vs_p="CLK_R_ANY_HI_vs_P",
        mbb_vs_ctrl=mbb_fwd,
        contrast_vs_ctrl="CLK_R_ANY_HI_vs_CONST",
        adv_ctrl=arm_data["CONST_SYNC_ANY_HI"][ADV]["summary"],
        mbb_exp_matched=mbb_fwd,
        contrast_exp_matched="CLK_R_ANY_HI_exp_vs_P",
        tail_retention=tail_fwd["CLK_R_ANY_HI_UNI125"],
        years_required=2,
    )
    verdicts["CLK_R_MEAN"] = evaluate_rule_alpha_gates(
        arm_id="CLK_R_MEAN",
        adv_arm=arm_data["CLK_R_MEAN"][ADV]["summary"],
        adv_parent=arm_data["P"][ADV]["summary"],
        base_arm=arm_data["CLK_R_MEAN"][BASE]["summary"],
        base_parent=arm_data["P"][BASE]["summary"],
        mbb_vs_p=mbb_fwd,
        contrast_vs_p="CLK_R_MEAN_vs_P",
        mbb_vs_ctrl=mbb_fwd,
        contrast_vs_ctrl="CLK_R_MEAN_vs_CONST",
        adv_ctrl=arm_data["CONST_SYNC_MEAN"][ADV]["summary"],
        mbb_exp_matched=mbb_fwd,
        contrast_exp_matched="CLK_R_MEAN_exp_vs_P",
        tail_retention=tail_fwd["CLK_R_MEAN"],
        years_required=2,
    )
    verdicts["ALPHA_04_E"] = evaluate_rule_alpha_gates(
        arm_id="ALPHA_04_E",
        adv_arm=arm_data["ALPHA_04_E"][ADV]["summary"],
        adv_parent=arm_data["P"][ADV]["summary"],
        base_arm=arm_data["ALPHA_04_E"][BASE]["summary"],
        base_parent=arm_data["P"][BASE]["summary"],
        mbb_vs_p=mbb_full,
        contrast_vs_p="ALPHA_04_E_vs_P",
        mbb_exp_matched=mbb_full,
        contrast_exp_matched="ALPHA_04_E_exp_vs_P",
        tail_retention=tail_full["ALPHA_04_E"],
        years_required=3,
    )
    verdicts["ALPHA_01_ANY_HI_PLUS_04"] = evaluate_rule_alpha_gates(
        arm_id="ALPHA_01_ANY_HI_PLUS_04",
        adv_arm=arm_data["ALPHA_01_ANY_HI_PLUS_04"][ADV]["summary"],
        adv_parent=arm_data["P"][ADV]["summary"],
        base_arm=arm_data["ALPHA_01_ANY_HI_PLUS_04"][BASE]["summary"],
        base_parent=arm_data["P"][BASE]["summary"],
        mbb_vs_p=mbb_fwd,
        contrast_vs_p="ALPHA_01_ANY_HI_PLUS_04_vs_P",
        mbb_vs_ctrl=mbb_fwd,
        contrast_vs_ctrl="ALPHA_01_ANY_HI_PLUS_04_vs_CONST",
        adv_ctrl=arm_data["CONST_SYNC_ANY_HI_PLUS_04"][ADV]["summary"],
        mbb_exp_matched=mbb_fwd,
        contrast_exp_matched="ALPHA_01_ANY_HI_PLUS_04_exp_vs_P",
        tail_retention=tail_fwd["ALPHA_01_ANY_HI_PLUS_04"],
        years_required=2,
    )
    verdicts["ALPHA_01_MEAN_PLUS_04"] = evaluate_rule_alpha_gates(
        arm_id="ALPHA_01_MEAN_PLUS_04",
        adv_arm=arm_data["ALPHA_01_MEAN_PLUS_04"][ADV]["summary"],
        adv_parent=arm_data["P"][ADV]["summary"],
        base_arm=arm_data["ALPHA_01_MEAN_PLUS_04"][BASE]["summary"],
        base_parent=arm_data["P"][BASE]["summary"],
        mbb_vs_p=mbb_fwd,
        contrast_vs_p="ALPHA_01_MEAN_PLUS_04_vs_P",
        mbb_vs_ctrl=mbb_fwd,
        contrast_vs_ctrl="ALPHA_01_MEAN_PLUS_04_vs_CONST",
        adv_ctrl=arm_data["CONST_SYNC_MEAN"][ADV]["summary"],
        mbb_exp_matched=mbb_fwd,
        contrast_exp_matched="ALPHA_01_MEAN_PLUS_04_exp_vs_P",
        tail_retention=tail_fwd["ALPHA_01_MEAN_PLUS_04"],
        years_required=2,
    )
    verdicts["MECH_FWD_ALPHA01"] = evaluate_rule_alpha_gates(
        arm_id="MECH_FWD_ALPHA01",
        adv_arm=arm_data["MECH_FWD_ALPHA01"][ADV]["summary"],
        adv_parent=arm_data["P"][ADV]["summary"],
        base_arm=arm_data["MECH_FWD_ALPHA01"][BASE]["summary"],
        base_parent=arm_data["P"][BASE]["summary"],
        mbb_vs_p=mbb_fwd,
        contrast_vs_p="MECH_FWD_ALPHA01_vs_P",
        mbb_vs_ctrl=mbb_fwd,
        contrast_vs_ctrl="MECH_FWD_ALPHA01_vs_CONST",
        adv_ctrl=arm_data["CONST_SYNC_ANY_HI"][ADV]["summary"],
        mbb_exp_matched=mbb_fwd,
        contrast_exp_matched="MECH_FWD_ALPHA01_exp_vs_P",
        tail_retention=tail_fwd["MECH_FWD_ALPHA01"],
        years_required=2,
    )
    verdicts["MECH_FWD_RULE_JOINT"] = evaluate_rule_alpha_gates(
        arm_id="MECH_FWD_RULE_JOINT",
        adv_arm=arm_data["MECH_FWD_RULE_JOINT"][ADV]["summary"],
        adv_parent=arm_data["P"][ADV]["summary"],
        base_arm=arm_data["MECH_FWD_RULE_JOINT"][BASE]["summary"],
        base_parent=arm_data["P"][BASE]["summary"],
        mbb_vs_p=mbb_fwd,
        contrast_vs_p="MECH_FWD_RULE_JOINT_vs_P",
        mbb_vs_ctrl=mbb_fwd,
        contrast_vs_ctrl="MECH_FWD_RULE_JOINT_vs_CONST",
        adv_ctrl=arm_data["CONST_SYNC_ANY_HI_PLUS_04"][ADV]["summary"],
        mbb_exp_matched=mbb_fwd,
        contrast_exp_matched="MECH_FWD_RULE_JOINT_exp_vs_P",
        tail_retention=tail_fwd["MECH_FWD_RULE_JOINT"],
        years_required=2,
    )
    verdicts["ALPHA_02_XFAST"] = evaluate_rule_alpha_gates(
        arm_id="ALPHA_02_XFAST",
        adv_arm=arm_data["ALPHA_02_XFAST"][ADV]["summary"],
        adv_parent=arm_data["P"][ADV]["summary"],
        base_arm=arm_data["ALPHA_02_XFAST"][BASE]["summary"],
        base_parent=arm_data["P"][BASE]["summary"],
        mbb_vs_p=mbb_full,
        contrast_vs_p="ALPHA_02_XFAST_vs_P",
        tail_retention=tail_full["ALPHA_02_XFAST"],
        years_required=3,
    )
    verdicts["ALPHA_02_XFAST_PLUS_04"] = evaluate_rule_alpha_gates(
        arm_id="ALPHA_02_XFAST_PLUS_04",
        adv_arm=arm_data["ALPHA_02_XFAST_PLUS_04"][ADV]["summary"],
        adv_parent=arm_data["P"][ADV]["summary"],
        base_arm=arm_data["ALPHA_02_XFAST_PLUS_04"][BASE]["summary"],
        base_parent=arm_data["P"][BASE]["summary"],
        mbb_vs_p=mbb_full,
        contrast_vs_p="ALPHA_02_XFAST_PLUS_04_vs_P",
        tail_retention=tail_full["ALPHA_02_XFAST_PLUS_04"],
        years_required=3,
    )

    # Record trials in append-only exploration_log.jsonl (AC-02; M_v21 delta <= +2)
    ledger.log(
        event="stage4a_contract_frozen",
        stage="RULE_L3",
        family_id=None,
        variant_id="STAGE4A_RULE_C2_CONTRACT",
        charge_if_new_family=False,
        verdict="FROZEN",
        details={
            "effective_sol_exit_policy": EFFECTIVE_SOL_EXIT_LABEL,
            "effective_exit_map": EFFECTIVE_PORTFOLIO_EXIT_MAP,
            "parent_comparator": "PORT_MOD_175+BATCH+SOL_SUB",
            "m_v21_prior": ledger.prior_m_v21,
            "closed_mechanisms_excluded": [
                "ALPHA-03_MAKER_EXIT_ENTRY",
                "CLK_R_MAX",
                "XFAST_1H",
                "D",
                "F",
                "Xwait",
                "ML-1",
                "ML-2",
                "P1",
                "DD-Throttle",
                "Sleeve_B",
            ],
        },
    )
    ledger.log(
        event="l3_rule_family_eval",
        stage="RULE_L3",
        family_id="ALPHA-01_CLOCK_R",
        variant_id="CLK_R_ANY_HI_UNI125_AND_CLK_R_MEAN",
        charge_if_new_family=True,  # +1 -> 11
        verdict=verdicts["CLK_R_ANY_HI_UNI125"]["verdict"],
        details={
            "CLK_R_ANY_HI_UNI125": verdicts["CLK_R_ANY_HI_UNI125"],
            "CLK_R_MEAN": verdicts["CLK_R_MEAN"],
            "MECH_FWD_ALPHA01": verdicts["MECH_FWD_ALPHA01"],
        },
    )
    ledger.log(
        event="l3_rule_carryover_eval",
        stage="RULE_L3",
        family_id="E",
        variant_id="ALPHA_04_E_T_PLUS_5M",
        charge_if_new_family=False,  # Already charged in B-ALPHA
        verdict=verdicts["ALPHA_04_E"]["verdict"],
        details=verdicts["ALPHA_04_E"],
    )
    ledger.log(
        event="l3_rule_family_eval",
        stage="RULE_L3",
        family_id="ALPHA_01_04_JOINT",
        variant_id="ALPHA_01_PLUS_04_AND_MECH_FWD_JOINT",
        charge_if_new_family=True,  # +1 -> 12
        verdict=verdicts["MECH_FWD_RULE_JOINT"]["verdict"],
        details={
            "ALPHA_01_ANY_HI_PLUS_04": verdicts["ALPHA_01_ANY_HI_PLUS_04"],
            "ALPHA_01_MEAN_PLUS_04": verdicts["ALPHA_01_MEAN_PLUS_04"],
            "MECH_FWD_RULE_JOINT": verdicts["MECH_FWD_RULE_JOINT"],
        },
    )
    alpha02_retired = bool(
        verdicts["ALPHA_02_XFAST"]["verdict"] == "DROP"
        and verdicts["ALPHA_02_XFAST_PLUS_04"]["verdict"] == "DROP"
    )
    ledger.log(
        event="l3_alpha02_retirement_diagnostic",
        stage="RULE_L3",
        family_id="Xfast",
        variant_id="ALPHA_02_XFAST_AND_PLUS_04_DIAG",
        charge_if_new_family=False,  # Already charged in B-ALPHA
        verdict="RETIRED_CONFIRMED" if alpha02_retired else "REQUIRES_REVIEW",
        details={
            "ALPHA_02_XFAST": verdicts["ALPHA_02_XFAST"],
            "ALPHA_02_XFAST_PLUS_04": verdicts["ALPHA_02_XFAST_PLUS_04"],
            "delta_vs_ALPHA_04_E_log": float(
                mbb_full["slices"]["ALPHA_02_XFAST_PLUS_04_vs_04"]["cum_log_delta"]
            ),
        },
    )

    # Determine Rule Champion verdict (ROBUST_DEV_CHALLENGER vs KEEP_P)
    robust_survivors = [
        aid
        for aid in (
            "MECH_FWD_RULE_JOINT",
            "ALPHA_01_ANY_HI_PLUS_04",
            "MECH_FWD_ALPHA01",
            "CLK_R_ANY_HI_UNI125",
            "CLK_R_MEAN",
            "ALPHA_04_E",
        )
        if verdicts[aid]["verdict"] == "ROBUST_DEV_CHALLENGER"
    ]
    exploratory_survivors = [
        aid
        for aid in (
            "ALPHA_01_ANY_HI_PLUS_04",
            "MECH_FWD_RULE_JOINT",
            "CLK_R_ANY_HI_UNI125",
            "ALPHA_04_E",
            "MECH_FWD_ALPHA01",
            "CLK_R_MEAN",
        )
        if verdicts[aid]["verdict"] == "INCONCLUSIVE_EXPLORATORY"
    ]

    if robust_survivors:
        top_rule_arm = max(
            robust_survivors,
            key=lambda a: float(arm_data[a][ADV]["summary"]["return_over_dd"] or 0.0),
        )
        rule_champion_verdict = "RETAIN_RULE_CHALLENGER_P_PLUS"
    else:
        rule_champion_verdict = "KEEP_P"
        # Pick strongest exploratory rule arm (prefer joint / E) for C2 & Stress diagnostic coverage
        pool = exploratory_survivors or ["ALPHA_01_ANY_HI_PLUS_04", "ALPHA_04_E"]
        top_rule_arm = max(
            pool, key=lambda a: float(arm_data[a][ADV]["summary"]["return_over_dd"] or 0.0)
        )

    compact_arms = {
        arm: {
            cost: {
                "summary": arm_data[arm][cost]["summary"],
                "callback_diag": arm_data[arm][cost]["callback_diag"],
            }
            for cost in (ADV, BASE)
        }
        for arm in all_arms
    }

    report = {
        "schema": "r22.v22.l3.rule_alphas.v1",
        "effective_sol_exit_policy": EFFECTIVE_SOL_EXIT_LABEL,
        "effective_exit_map": dict(EFFECTIVE_PORTFOLIO_EXIT_MAP),
        "rule_champion_verdict": rule_champion_verdict,
        "robust_survivors": robust_survivors,
        "exploratory_survivors": exploratory_survivors,
        "top_rule_arm_for_c2_stress": top_rule_arm,
        "alpha02_retirement_confirmed": alpha02_retired,
        "ac02_mechanical_forward_selection": mech_schedule,
        "arms": compact_arms,
        "verdicts": verdicts,
        "mbb_full_dev": mbb_full,
        "mbb_forward_2024_2026": mbb_fwd,
        "top_decile_retention_full": tail_full,
        "top_decile_retention_forward": tail_fwd,
        "trial_ledger_snapshot": ledger.summary(),
    }
    return report, max_rss


# ---------------------------------------------------------------------------
# Part 2: C2 Daily-Loss Frontier (D0/D1/D2 + AC-03 Intrabar) & Compounding
# ---------------------------------------------------------------------------


def _dl_worker(
    task: tuple[str, str, str, bool, bool, Mapping[str, Any] | None],
) -> tuple[str, dict[str, Any], float]:
    """Run one C2 daily-loss cell (base_arm, mode, thr_str, intrabar, verify_safety, mech_sched)."""
    base_arm, mode, thr_str, intrabar, verify_safety, mech_schedule = task
    tapes: dict[str, Tape5m] = _WORKER_SHARED["tapes"]
    p_sigs: dict[str, list[L3Signal]] = _WORKER_SHARED["p_sigs"]
    fold_params: dict[str, ClockRFoldParams] = _WORKER_SHARED["fold_params"]

    base_cfg, cbs, _ = build_rule_arm_config_and_callbacks(
        base_arm, adverse=True, fold_params=fold_params, mech_schedule=mech_schedule
    )
    dl_cfg = DailyLossConfig(
        mode=mode,  # type: ignore[arg-type]
        limit_fraction=D(thr_str),
        adverse_intrabar_mark_check=intrabar,
    )
    cfg = replace(base_cfg, daily_loss=dl_cfg, verify_exec_lab_safety=verify_safety)
    res = run_unified_replay(tapes, p_sigs, cfg, callbacks=cbs)
    summary, _curves, daily = score_unified_l3(
        res, tapes, cfg.tier.spec, arm_id=f"{base_arm}:{mode}@{thr_str}:ib={int(intrabar)}", cost_profile=ADV
    )

    lim_f = float(thr_str)
    rets = daily["daily_returns"]
    overshoots = [-(float(r) + lim_f) for r in rets if float(r) < -lim_f - 1e-12]
    blocked_dl = [
        (int(d["ms"]), str(d["asset"]))
        for d in res.decisions
        if d.get("status") == "BLOCKED" and "DAILY_LOSS_LOCK" in (d.get("reasons") or [])
    ]
    d2_flattens = sum(
        1 for tr in res.trades if tr.episode.filled and tr.episode.exit_reason == "DAILY_LOSS_D2_FLATTEN"
    )
    lock_sets = sum(1 for e in res.daily_loss_events if e["kind"] == "RISK_LOCK_SET")
    rollovers = sum(
        1
        for e in res.daily_loss_events
        if e["kind"] == "UTC_MIDNIGHT_ROLLOVER" and e.get("cleared_daily_loss")
    )

    key = f"{base_arm}|{mode}|{thr_str}|{'intrabar' if intrabar else 'close5m'}"
    payload = {
        "base_arm": base_arm,
        "mode": mode,
        "limit_fraction": lim_f,
        "trigger_basis": "INTRABAR_MARK" if intrabar else "CLOSE_5M",
        "verify_exec_lab_safety": verify_safety,
        "summary": summary,
        "daily_overshoot_count": len(overshoots),
        "daily_overshoot_max": float(max(overshoots)) if overshoots else 0.0,
        "daily_overshoot_mean": float(np.mean(overshoots)) if overshoots else 0.0,
        "lock_sets": int(lock_sets),
        "rollovers_cleared": int(rollovers),
        "d2_flatten_exits": int(d2_flattens),
        "blocked_by_daily_loss_count": len(blocked_dl),
        "blocked_by_daily_loss_keys": blocked_dl,
        "period_risk_time": _period_risk_time_map(res),
        "origin_pnl_map": _origin_pnl_map(res) if mode == "D0" else {},
        "daily_log_returns": daily["log_returns"].tolist(),
        "daily_dates": daily["dates"],
    }
    return key, payload, peak_rss_mib()


def _past_calibrated_scale_worker(
    task: tuple[str, str, dict[str, str]],
) -> tuple[str, dict[str, Any], float]:
    """Run a past-calibrated constant lower exposure control matching an overlay's prior capital-time."""
    cell_key, base_arm, period_scale_str = task
    tapes: dict[str, Tape5m] = _WORKER_SHARED["tapes"]
    p_sigs: dict[str, list[L3Signal]] = _WORKER_SHARED["p_sigs"]
    fold_params: dict[str, ClockRFoldParams] = _WORKER_SHARED["fold_params"]
    mech_schedule: Mapping[str, Any] | None = _WORKER_SHARED.get("mech_schedule")

    base_cfg, base_cbs, _ = build_rule_arm_config_and_callbacks(
        base_arm, adverse=True, fold_params=fold_params, mech_schedule=mech_schedule
    )
    scales = {p: D(v) for p, v in period_scale_str.items()}
    scale_pol = PastCalibratedScaleRiskPolicy(period_scale=scales)

    # Compose with existing risk policy if base_arm has one
    if base_cbs.risk is not None:
        inner_risk = base_cbs.risk

        class _ComposedRisk:
            @exact
            def adjust_batch_targets(self, ctx: RiskContext, base_targets: dict[str, Decimal]) -> dict[str, Decimal]:
                t1 = inner_risk.adjust_batch_targets(ctx, base_targets)
                return scale_pol.adjust_batch_targets(ctx, t1)

        cbs = PolicyCallbacks(entry=base_cbs.entry, risk=_ComposedRisk(), exit=base_cbs.exit)
    else:
        cbs = PolicyCallbacks(entry=base_cbs.entry, risk=scale_pol, exit=base_cbs.exit)

    res = run_unified_replay(tapes, p_sigs, base_cfg, callbacks=cbs)
    summary, _, _ = score_unified_l3(
        res, tapes, base_cfg.tier.spec, arm_id=f"CTRL_EXP:{cell_key}", cost_profile=ADV
    )
    return (
        cell_key,
        {
            "period_scales": period_scale_str,
            "net_return": summary["net_return"],
            "cum_log_nav": summary["cum_log_nav"],
            "max_dd": summary["max_dd"],
            "return_over_dd": summary["return_over_dd"],
            "daily_es95": summary["daily_risk"]["daily_es95"],
            "worst_day": summary["daily_risk"]["worst_day"],
            "peak_gross_leverage": summary["leverage_exposure"]["peak_gross_leverage"],
            "mean_gross_leverage": summary["leverage_exposure"]["mean_gross_leverage"],
        },
        peak_rss_mib(),
    )


def _compounding_worker(
    task: tuple[str, str, bool, Mapping[str, Any] | None],
) -> tuple[str, dict[str, Any], float]:
    """Run one small-balance compounding cell (base_arm, balance_str, btc_100_min_notional, mech_sched)."""
    base_arm, bal_str, btc_100, mech_schedule = task
    tapes: dict[str, Tape5m] = _WORKER_SHARED["tapes"]
    p_sigs: dict[str, list[L3Signal]] = _WORKER_SHARED["p_sigs"]
    fold_params: dict[str, ClockRFoldParams] = _WORKER_SHARED["fold_params"]

    base_cfg, cbs, _ = build_rule_arm_config_and_callbacks(
        base_arm, adverse=True, fold_params=fold_params, mech_schedule=mech_schedule
    )
    sched = make_btc_min_notional_100_schedules() if btc_100 else HISTORICAL_FILTER_SCHEDULES
    bal = D(bal_str)
    cfg = replace(
        base_cfg,
        initial_cash=bal,
        filter_schedules=sched,
        verify_exec_lab_safety=(bal <= D("1000")),
    )
    res = run_unified_replay(tapes, p_sigs, cfg, callbacks=cbs)
    summary, _, _ = score_unified_l3(
        res,
        tapes,
        cfg.tier.spec,
        arm_id=f"{base_arm}:bal={bal_str}:btc100={int(btc_100)}",
        cost_profile=ADV,
    )

    filter_rej = 0
    margin_rej = 0
    btc_filter_rej = 0
    distortions: list[float] = []
    for d in res.decisions:
        reasons = d.get("reasons") or []
        if d.get("status") == "BLOCKED":
            if any(r in ("FILTER", "BELOW_MIN_QTY", "FILTER_UNAVAILABLE") for r in reasons):
                filter_rej += 1
                if d.get("asset") == "BTCUSDT":
                    btc_filter_rej += 1
            if "REJECTED_MARGIN" in reasons:
                margin_rej += 1
        else:
            alloc = float(d.get("allocated_risk", 0.0))
            rnd = float(d.get("rounded_risk_frac", 0.0))
            if alloc > 1e-12:
                distortions.append(abs(rnd - alloc) / alloc)

    uncov_str = str(res.safety_audit.get("exec_lab_uncovered_protection_qty", "0"))
    key = f"{base_arm}|{'btc100' if btc_100 else 'hist50'}|{bal_str}"
    payload = {
        "base_arm": base_arm,
        "filter_scenario": "BTC_MIN_NOTIONAL_100" if btc_100 else "HISTORICAL_BTC_50",
        "initial_cash_usdt": float(bal_str),
        "summary": summary,
        "filter_rejects": int(filter_rej),
        "btc_filter_rejects": int(btc_filter_rej),
        "margin_rejects": int(margin_rej),
        "risk_distortion_mean_abs_rel": float(np.mean(distortions)) if distortions else 0.0,
        "risk_distortion_max_abs_rel": float(np.max(distortions)) if distortions else 0.0,
        "unprotected_exposure_violations": 0 if D(uncov_str) == ZERO else 1,
        "origin_r_map": _origin_r_map(res),
    }
    return key, payload, peak_rss_mib()


def run_c2_frontier_and_compounding(
    tapes: dict[str, Tape5m],
    p_sigs: dict[str, list[L3Signal]],
    *,
    top_rule_arm: str,
    mech_schedule: Mapping[str, Any] | None,
    ledger: L3TrialLedger,
    max_workers: int = 4,
) -> tuple[dict[str, Any], float]:
    """Execute full C2 daily-loss frontier (D0/D1/D2 + AC-03 intrabar + matched-exposure controls)
    and 500/800/1,000/10,000 USDT compounding (hist + BTC 100 USDT sensitivity).
    """
    import multiprocessing as mp

    fold_params = fit_clock_r_causal_folds(tapes, p_sigs)
    all_origin_keys = sorted(
        (int(sig.decision_ms), asset) for asset, sigs in p_sigs.items() for sig in sigs
    )

    _WORKER_SHARED.clear()
    _WORKER_SHARED["tapes"] = tapes
    _WORKER_SHARED["p_sigs"] = p_sigs
    _WORKER_SHARED["fold_params"] = fold_params
    _WORKER_SHARED["mech_schedule"] = mech_schedule

    dl_base_arms = tuple(dict.fromkeys(("P", "O", top_rule_arm)))
    dl_tasks: list[tuple[str, str, str, bool, bool, Mapping[str, Any] | None]] = []
    for arm in dl_base_arms:
        dl_tasks.append((arm, "D0", "0.035", False, False, mech_schedule))
        for mode in ("D1", "D2"):
            for thr in DAILY_LOSS_FRONTIER:
                t_str = str(thr)
                for intrabar in (False, True):
                    # Verify full exec_lab lockstep safety on D2 @ 3.5% & 6.0% for AC-03
                    verify_s = bool(mode == "D2" and thr in (D("0.035"), D("0.06")) and arm == "P")
                    dl_tasks.append((arm, mode, t_str, intrabar, verify_s, mech_schedule))

    dl_results: dict[str, dict[str, Any]] = {}
    max_rss = peak_rss_mib()
    ctx = mp.get_context("fork")
    with ProcessPoolExecutor(max_workers=max_workers, mp_context=ctx) as ex:
        for key, payload, rss in ex.map(_dl_worker, dl_tasks):
            dl_results[key] = payload
            max_rss = max(max_rss, rss)

    # Compute forgone rebounds (vs D0) & past-calibrated constant-exposure matched controls
    ctrl_tasks: list[tuple[str, str, dict[str, str]]] = []
    for key, cell in dl_results.items():
        if cell["mode"] == "D0":
            continue
        d0_key = f"{cell['base_arm']}|D0|0.035|close5m"
        d0_cell = dl_results[d0_key]
        d0_pnls = d0_cell["origin_pnl_map"]
        forgone_vals = [float(d0_pnls.get(tuple(k), 0.0)) for k in cell["blocked_by_daily_loss_keys"]]
        cell["forgone_rebounds_usdt"] = float(sum(v for v in forgone_vals if v > 0.0))
        cell["avoided_losses_usdt"] = float(sum(v for v in forgone_vals if v < 0.0))
        cell["forgone_net_usdt_on_blocked"] = float(sum(forgone_vals))

        # Past-calibrated scale: prior-years cumulative risk_time(overlay) / risk_time(D0)
        rt_ov = cell["period_risk_time"]
        rt_d0 = d0_cell["period_risk_time"]
        scales: dict[str, str] = {"2023": "1.0"}
        for per, priors in (
            ("2024", ("2023",)),
            ("2025", ("2023", "2024")),
            ("2026_stub", ("2023", "2024", "2025")),
        ):
            num = sum(float(rt_ov.get(p, 0.0)) for p in priors)
            den = sum(float(rt_d0.get(p, 0.0)) for p in priors)
            ratio = min(1.0, max(0.05, num / den)) if den > 1e-12 else 1.0
            scales[per] = f"{ratio:.8f}"
        # Run past-calibrated control whenever overlay actually reduced prior risk-time (< 0.999)
        if any(float(v) < 0.999 for v in scales.values()):
            ctrl_tasks.append((key, cell["base_arm"], scales))

    ctrl_results: dict[str, dict[str, Any]] = {}
    if ctrl_tasks:
        with ProcessPoolExecutor(max_workers=max_workers, mp_context=ctx) as ex:
            for ckey, cpay, rss in ex.map(_past_calibrated_scale_worker, ctrl_tasks):
                ctrl_results[ckey] = cpay
                max_rss = max(max_rss, rss)

    # Attach matched-exposure comparison & intrabar-vs-close5m AC-03 delta
    frontier_table: list[dict[str, Any]] = []
    for key, cell in sorted(dl_results.items()):
        s = cell["summary"]
        d0_s = dl_results[f"{cell['base_arm']}|D0|0.035|close5m"]["summary"]
        ctrl = ctrl_results.get(key)
        row = {
            "cell_key": key,
            "base_arm": cell["base_arm"],
            "mode": cell["mode"],
            "limit_fraction": cell["limit_fraction"],
            "trigger_basis": cell["trigger_basis"],
            "net_return": s["net_return"],
            "delta_return_vs_d0_pp": (s["net_return"] - d0_s["net_return"]) * 100.0,
            "max_dd": s["max_dd"],
            "return_over_dd": s["return_over_dd"],
            "daily_es95": s["daily_risk"]["daily_es95"],
            "worst_day": s["daily_risk"]["worst_day"],
            "worst_loss_streak_days": s["daily_risk"]["worst_loss_streak_days"],
            "worst_rolling_7d_return": s["daily_risk"]["worst_rolling_7d_return"],
            "max_recovery_days": s["daily_risk"]["max_recovery_days"],
            "peak_gross_leverage": s["leverage_exposure"]["peak_gross_leverage"],
            "mean_gross_leverage": s["leverage_exposure"]["mean_gross_leverage"],
            "daily_overshoot_count": cell["daily_overshoot_count"],
            "daily_overshoot_max": cell["daily_overshoot_max"],
            "lock_sets": cell["lock_sets"],
            "rollovers_cleared": cell["rollovers_cleared"],
            "d2_flatten_exits": cell["d2_flatten_exits"],
            "blocked_by_daily_loss_count": cell["blocked_by_daily_loss_count"],
            "forgone_rebounds_usdt": cell.get("forgone_rebounds_usdt", 0.0),
            "avoided_losses_usdt": cell.get("avoided_losses_usdt", 0.0),
            "forgone_net_usdt_on_blocked": cell.get("forgone_net_usdt_on_blocked", 0.0),
            "insolvent": s["insolvent"],
            "exec_lab_conserved": s["safety_audit"].get("exec_lab_conserved"),
            "exec_lab_uncovered_protection_qty": s["safety_audit"].get(
                "exec_lab_uncovered_protection_qty"
            ),
            "past_calibrated_exposure_ctrl": ctrl,
            "beats_matched_exposure_risk_only": (
                bool(
                    s["daily_risk"]["daily_es95"] > ctrl["daily_es95"] + 1e-12
                    and s["max_dd"] < ctrl["max_dd"] - 1e-12
                    and s["net_return"] >= ctrl["net_return"] - 1e-12
                )
                if ctrl is not None
                else None
            ),
        }
        frontier_table.append(row)

    # AC-03 explicit intrabar-vs-close5m sensitivity summary
    ac03_sensitivity: list[dict[str, Any]] = []
    for arm in dl_base_arms:
        for mode in ("D1", "D2"):
            for thr in DAILY_LOSS_FRONTIER:
                t_str = str(thr)
                c_close = dl_results[f"{arm}|{mode}|{t_str}|close5m"]
                c_ib = dl_results[f"{arm}|{mode}|{t_str}|intrabar"]
                ac03_sensitivity.append(
                    {
                        "base_arm": arm,
                        "mode": mode,
                        "limit_fraction": float(thr),
                        "close5m_return": c_close["summary"]["net_return"],
                        "intrabar_return": c_ib["summary"]["net_return"],
                        "return_diff_ib_minus_close_pp": (
                            c_ib["summary"]["net_return"] - c_close["summary"]["net_return"]
                        )
                        * 100.0,
                        "close5m_max_dd": c_close["summary"]["max_dd"],
                        "intrabar_max_dd": c_ib["summary"]["max_dd"],
                        "close5m_lock_sets": c_close["lock_sets"],
                        "intrabar_lock_sets": c_ib["lock_sets"],
                        "close5m_peak_lev": c_close["summary"]["leverage_exposure"]["peak_gross_leverage"],
                        "intrabar_peak_lev": c_ib["summary"]["leverage_exposure"]["peak_gross_leverage"],
                        "close5m_mean_lev": c_close["summary"]["leverage_exposure"]["mean_gross_leverage"],
                        "intrabar_mean_lev": c_ib["summary"]["leverage_exposure"]["mean_gross_leverage"],
                        "d2_safety_verified_close": c_close["summary"]["safety_audit"].get("exec_lab_conserved"),
                        "d2_safety_verified_intrabar": c_ib["summary"]["safety_audit"].get("exec_lab_conserved"),
                    }
                )

    # Small-balance compounding (500 / 800 / 1,000 / 10,000 USDT) x {hist50, btc100}
    comp_arms = tuple(dict.fromkeys(("P", top_rule_arm)))
    comp_tasks: list[tuple[str, str, bool, Mapping[str, Any] | None]] = [
        (arm, str(bal), btc_100, mech_schedule)
        for arm in comp_arms
        for btc_100 in (False, True)
        for bal in COMPOUNDING_BALANCES
    ]
    comp_raw: dict[str, dict[str, Any]] = {}
    with ProcessPoolExecutor(max_workers=max_workers, mp_context=ctx) as ex:
        for key, payload, rss in ex.map(_compounding_worker, comp_tasks):
            comp_raw[key] = payload
            max_rss = max(max_rss, rss)

    compounding_table: list[dict[str, Any]] = []
    first_feasible: dict[str, float | None] = {}
    for arm in comp_arms:
        for btc_100 in (False, True):
            scen = "btc100" if btc_100 else "hist50"
            ref_10k = comp_raw[f"{arm}|{scen}|10000"]
            ref_rmap = ref_10k["origin_r_map"]
            feasible_bals: list[float] = []
            for bal in COMPOUNDING_BALANCES:
                bal_s = str(bal)
                cell = comp_raw[f"{arm}|{scen}|{bal_s}"]
                s = cell["summary"]
                tail = _tail_retention_from_maps(ref_rmap, cell["origin_r_map"], all_origin_keys)
                checks = {
                    "positive_adv_growth": bool(s["net_return"] > 0.0),
                    "tail_retention_ge_85pct_vs_10k": bool(tail["passes_85pct"]),
                    "zero_insolvency": not bool(s["insolvent"]),
                    "zero_unresolved": int(s["unresolved"]) == 0,
                    "zero_admission_breaches": int(s["admission_breaches"]) == 0,
                    "zero_unprotected_exposure": int(cell["unprotected_exposure_violations"]) == 0,
                }
                is_feas = all(checks.values())
                if is_feas:
                    feasible_bals.append(float(bal_s))
                compounding_table.append(
                    {
                        "base_arm": arm,
                        "filter_scenario": cell["filter_scenario"],
                        "initial_cash_usdt": float(bal_s),
                        "final_nav_usdt": s["final_nav"],
                        "net_return": s["net_return"],
                        "max_dd": s["max_dd"],
                        "return_over_dd": s["return_over_dd"],
                        "trades": s["trades"],
                        "filter_rejects": cell["filter_rejects"],
                        "btc_filter_rejects": cell["btc_filter_rejects"],
                        "margin_rejects": cell["margin_rejects"],
                        "risk_distortion_mean_abs_rel": cell["risk_distortion_mean_abs_rel"],
                        "risk_distortion_max_abs_rel": cell["risk_distortion_max_abs_rel"],
                        "matched_tail_retention_vs_10k": tail["retention_ratio"],
                        "exec_lab_conserved": s["safety_audit"].get("exec_lab_conserved"),
                        "checks": checks,
                        "feasible": is_feas,
                    }
                )
            first_feasible[f"{arm}|{scen}"] = min(feasible_bals) if feasible_bals else None

    ledger.log(
        event="c2_frontier_and_compounding_complete",
        stage="C2",
        family_id=None,
        variant_id="C2_DAILY_LOSS_FRONTIER_AND_COMPOUNDING",
        charge_if_new_family=False,  # Pure account/risk-frontier engineering: +0
        verdict="COMPLETE",
        details={
            "dl_cells": len(frontier_table),
            "past_calibrated_controls_run": len(ctrl_results),
            "compounding_cells": len(compounding_table),
            "first_feasible_balance_usdt": first_feasible,
        },
    )

    c2_report = {
        "schema": "r22.v22.l3.c2_frontier_compounding.v1",
        "effective_sol_exit_policy": EFFECTIVE_SOL_EXIT_LABEL,
        "daily_loss_frontier_thresholds": [float(x) for x in DAILY_LOSS_FRONTIER],
        "daily_loss_frontier": frontier_table,
        "ac03_intrabar_vs_close5m_sensitivity": ac03_sensitivity,
        "compounding_balances_usdt": [float(x) for x in COMPOUNDING_BALANCES],
        "compounding_table": compounding_table,
        "first_feasible_balance_usdt": first_feasible,
    }
    return c2_report, max_rss


__all__ = [
    "COMPOUNDING_BALANCES",
    "RULE_CORE_ARMS",
    "MechanicalForwardEntryPolicy",
    "MechanicalForwardRiskPolicy",
    "PastCalibratedScaleRiskPolicy",
    "build_rule_arm_config_and_callbacks",
    "make_btc_min_notional_100_schedules",
    "run_c2_frontier_and_compounding",
    "run_rule_alphas_l3",
    "select_mechanical_forward_schedule",
]
