"""Checkpoint 2 (B1): Distillation (D) vs Direct Causal Factors (R, F) vs Entry Timing (E) & Intersection (H).

Implements S2_HYBRID_ML_PLAN.md §2 & §3 B1 with strict causality, paired L1/L2 separation,
and exact forked-P Decimal portfolio-cap attribution:
  - Expanding calendar-year training ONLY (2023 warm-up -> P fallback; 2024/2025/2026_stub active),
    requiring ``origin_ms + 74h10m < fold_start_ms`` and ``label_maturity_ms < fold_start_ms``.
  - ``D``: Frozen reconciliation (689 / 889 + diagnostic P transfer, preserving zero-fill ONLY
    for frozen diagnostic) AND strictly forward causal refit (signed Ridge alpha=20, 15 features,
    Hydrogen/Neon High/Sol 25/25/50%, exclude 16 unavailable Sol rows from Sol fit only, train q89,
    HI only for sync >= 2, OV4 1.25/1.00/0.50 on MOD 0.0175 clipped at 2.5% + portfolio grants).
    Includes mandatory 2023 warm-up diagnostics: q85/q89/q90 sensitivity & 2024 vs 2025/2026
    sample-growth stability (attribution ONLY, zero retuning).
  - ``R``: Zero-teacher direct candle-shape ranker ``signed_body/range - counter_wick/range``
    (zero range = missing -> P fallback), same q89 & OV4 action.
  - ``F``: Zero-teacher L2 Logistic (C=1, 6 standardized features: body, counter-wick, rel vol,
    signed spot/perp flow, signed funding, sync) predicting positive signed 4H close change
    across all prior mature Q40 opportunities (zero PnL target), plus identical-set sync-only
    control and structure/flow/sync ablations on L1 train/OOF scores.
  - ``E``: Rejection entry timing when ``counter_wick > abs(body)`` — wait 1 completed 5m bar,
    enter only if close still beyond frozen original channel and original stop not crossed,
    freeze initial stop / origin cap / raw Batch, resize at actionable quote, recheck feasibility,
    run natively on ``lifecycle.py``; attribute avoided traps vs missed winners.
  - ``H``: Conditional intersection tested ONLY if D and F each have unique false positives for
    signed 4H progress and their intersection beats both in precision on earlier forward sync groups.
  - Matched-risk allocation control (uniform budget redistribution within each eligible sync batch)
    and constant sync uplift control (matching prior training mean sync multiplier), under identical
    PORT_MOD_175 caps.
"""

from __future__ import annotations

import gzip
import json
import math
from collections import defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal
from heapq import heappop, heappush
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from .._common import ZERO, D, ResearchError, exact
from ..records import LookaheadError
from . import lifecycle as life
from .s2_v15_exec_contracts import (
    DEV_CUTOFF_MS,
    MS_1H,
    MS_4H,
    MS_5M,
    OOS_START_MS,
    EpisodeResult,
    V15AssetPath,
)
from .s2_v15_exec_kernel import L3Signal, _EpisodeSettled
from .s2_v15_exec_tape import Tape5m, to_dec
from .s2_v15_short72_contracts import (
    ASSETS,
    COSTS,
    PURGE_72H_MS,
    make_short72_paths,
)
from .s2_v15_short72_exec import _X3ProtEpisodeManager
from .s2_v20_port_engine import (
    INITIAL,
    PHASES,
    PortfolioResult,
    Trade,
    prepare,
)
from .s2_v20_port_risk import FLOOR, TIERS, Exposure, PortfolioRiskSpec, Request, allocate_batch
from .s2_v21_a_port import VARIANT_BY_NAME, _compute_4h_marked_exposure, variant_signals_v21
from .s2_v22_b0_align import EXPECTED_FROZEN_DISTILL_SHA256, PILOT_DIR, WAVE1_DIR, B0Bundle
from .s2_v22_b_stats import (
    ALL_PERIODS,
    CAL_END_EXCL_MS,
    FOLD_2023_START_MS,
    FOLD_2024_START_MS,
    FORWARD_CALENDAR_FOLDS,
    FORWARD_PERIODS,
    MBB_BLOCK_LENGTHS,
    MBB_RESAMPLES,
    MBB_SEED,
    TrialLedger,
    evaluate_simultaneous_mbb,
    paired_slice_breakdowns,
)

BASE, ADV = COSTS
BASE_MECH_DIR = Path("/root/workspace/quant/evidence/PKG-R22-S2-MECH-SCREENS-20261216/cache")
BASE_F4_DIR = Path(
    "/root/workspace/quant/evidence/PKG-R22-V20-B-PATH-20261217/feature_cache/frame=4h"
)

_ONE = D("1")
_HALF = D("0.5")
_OV4_HI = D("1.25")
_MOD_UNIT = TIERS["PORT_MOD_175"].per_trade_risk  # D("0.0175")
_MAX_INDIV_REQ = D("0.025")

FCOLS15: tuple[str, ...] = (
    "sync_batch",
    "t0_counter_wick",
    "t0_body_ratio",
    "t0_vol_rel",
    "prior_atr_rank",
    "comp_score",
    "range_exp",
    "ema_stretch_signed",
    "er_4h",
    "spot_perp_signed",
    "taker_imb_signed",
    "cvd_signed",
    "funding_3d_signed",
    "prem_dev_signed",
    "breadth_signed",
)

SIGNED_FEATURES_15: tuple[str, ...] = (
    "ema_stretch_signed",
    "spot_perp_signed",
    "taker_imb_signed",
    "cvd_signed",
    "funding_3d_signed",
    "prem_dev_signed",
    "breadth_signed",
)

F_MODEL_FEATURES: tuple[str, ...] = (
    "t0_body_ratio",
    "t0_counter_wick",
    "t0_vol_rel",
    "spot_perp_signed",
    "funding_3d_signed",
    "sync_batch",
)

F_ABLATION_SPECS: dict[str, tuple[str, ...]] = {
    "F_structure_only": ("t0_body_ratio", "t0_counter_wick", "t0_vol_rel"),
    "F_flow_only": ("spot_perp_signed", "funding_3d_signed"),
    "F_sync_only": ("sync_batch",),
    "F_structure_plus_flow": (
        "t0_body_ratio",
        "t0_counter_wick",
        "t0_vol_rel",
        "spot_perp_signed",
        "funding_3d_signed",
    ),
    "F_full": F_MODEL_FEATURES,
}

# Pre-registered contract frozen prior to inspecting any new DEV economic outcomes
B1_MANIFEST_CONTRACT: dict[str, Any] = {
    "stage": "B1_SIGNAL_FILTER_ENTRY",
    "parent_comparator": "PORT_MOD_175+BATCH+SOL_SUB",
    "family_ids": ["D", "R", "F", "E", "H"],
    "folds": {
        "warmup": "2023 (P fallback on unsupported clocks for D/R/F/H; E has full 2023-2026 support)",
        "active_forward": ["2024", "2025", "2026_stub"],
        "purge_ms": PURGE_72H_MS,
        "strict_inequality": "origin_ms + 267_000_000 < fold_start_ms and label_maturity_ms < fold_start_ms",
    },
    "action_equations": {
        "ov4_multipliers_on_mod_0175": {
            "HI_sync_ge2": 1.25,
            "other_sync_ge2": 1.00,
            "isolated": 0.50,
        },
        "individual_request_clip": 0.025,
        "portfolio_caps": {k: float(v) for k, v in vars(TIERS["PORT_MOD_175"]).items()},
        "primary_quantile": 0.89,
        "warmup_sensitivity_quantiles_attribution_only": [0.85, 0.89, 0.90],
        "hi_eligibility": "same_side_batch >= 2",
    },
    "costs": {"primary": ADV, "agreement": BASE},
    "controls": [
        "P (PORT_MOD_175+BATCH+SOL_SUB)",
        "CTRL_MATCHED_RISK (uniform requested budget redistribution inside each eligible sync batch)",
        "CTRL_CONST_SYNC_UPLIFT (prior training mean sync uplift applied uniformly to sync >= 2)",
    ],
    "selection_stop_rules": {
        "require_adv_positive_vs_p_and_controls": True,
        "require_base_direction_agrees": True,
        "min_years_improved_forward_3": 2,
        "min_years_improved_full_4": 3,
        "min_parent_top_decile_retention": 0.85,
        "robust_claim_requires_sim_mbb_ci95_lo_gt_0_both_14d_28d": True,
    },
}


# ---------------------------------------------------------------------------
# 0. Exact Pure-NumPy ML Primitives (Zero sklearn/scipy Runtime Dependency)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _NumpyStandardScaler:
    mean_: np.ndarray
    scale_: np.ndarray

    @classmethod
    def fit(cls, x: np.ndarray) -> _NumpyStandardScaler:
        arr = np.asarray(x, dtype=np.float64)
        mu = np.mean(arr, axis=0)
        sd = np.std(arr, axis=0, ddof=0)
        sd = np.where(sd > 1e-12, sd, 1.0)
        return cls(mean_=mu, scale_=sd)

    def transform(self, x: np.ndarray) -> np.ndarray:
        return (np.asarray(x, dtype=np.float64) - self.mean_) / self.scale_


@dataclass(frozen=True)
class _NumpyRidge:
    coef_: np.ndarray
    intercept_: float

    @classmethod
    def fit(cls, x: np.ndarray, y: np.ndarray, *, alpha: float = 20.0) -> _NumpyRidge:
        xa = np.asarray(x, dtype=np.float64)
        ya = np.asarray(y, dtype=np.float64)
        x_mu = np.mean(xa, axis=0)
        y_mu = float(np.mean(ya))
        xc = xa - x_mu
        yc = ya - y_mu
        d = xa.shape[1]
        gram = xc.T @ xc + float(alpha) * np.eye(d, dtype=np.float64)
        w = np.linalg.solve(gram, xc.T @ yc)
        b = float(y_mu - float(x_mu @ w))
        return cls(coef_=w, intercept_=b)

    def predict(self, x: np.ndarray) -> np.ndarray:
        return np.asarray(x, dtype=np.float64) @ self.coef_ + self.intercept_


@dataclass(frozen=True)
class _NumpyL2Logistic:
    coef_: np.ndarray  # shape (1, d)
    intercept_: np.ndarray  # shape (1,)

    @classmethod
    def fit(
        cls,
        x: np.ndarray,
        y: np.ndarray,
        *,
        c_reg: float = 1.0,
        max_iter: int = 200,
        tol: float = 1e-12,
    ) -> _NumpyL2Logistic:
        """Exact Newton-Raphson matching sklearn LogisticRegression(C=c_reg, penalty='l2')."""
        xa = np.asarray(x, dtype=np.float64)
        ya = np.asarray(y, dtype=np.float64)
        n, d = xa.shape
        inv_c = 1.0 / float(c_reg)
        z_aug = np.column_stack((np.ones(n, dtype=np.float64), xa))
        theta = np.zeros(d + 1, dtype=np.float64)
        p_bar = float(np.clip(np.mean(ya), 1e-6, 1.0 - 1e-6))
        theta[0] = float(math.log(p_bar / (1.0 - p_bar)))
        pen = np.array([0.0] + [inv_c] * d, dtype=np.float64)

        def _loss(th: np.ndarray) -> float:
            eta = z_aug @ th
            ll = (
                np.where(eta >= 0.0, eta + np.log1p(np.exp(-eta)), np.log1p(np.exp(eta))) - ya * eta
            )
            return float(np.sum(ll) + 0.5 * inv_c * np.dot(th[1:], th[1:]))

        for _ in range(max_iter):
            eta = np.clip(z_aug @ theta, -35.0, 35.0)
            p = 1.0 / (1.0 + np.exp(-eta))
            grad = z_aug.T @ (p - ya) + pen * theta
            if float(np.max(np.abs(grad))) < tol:
                break
            w_diag = np.maximum(p * (1.0 - p), 1e-12)
            hess = (z_aug.T * w_diag) @ z_aug + np.diag(pen)
            hess[0, 0] += 1e-12
            step = np.linalg.solve(hess, grad)
            cur = _loss(theta)
            slope = float(np.dot(grad, step))
            alpha = 1.0
            while alpha >= 1e-10:
                cand = theta - alpha * step
                if _loss(cand) <= cur - 1e-4 * alpha * slope:
                    theta = cand
                    break
                alpha *= 0.5
            else:
                theta = theta - alpha * step
        return cls(coef_=theta[1:].reshape(1, -1), intercept_=np.array([float(theta[0])]))

    def predict_proba(self, x: np.ndarray) -> np.ndarray:
        eta = np.clip(
            np.asarray(x, dtype=np.float64) @ self.coef_[0] + float(self.intercept_[0]), -35.0, 35.0
        )
        p1 = 1.0 / (1.0 + np.exp(-eta))
        return np.column_stack((1.0 - p1, p1))


def _brier_score(y_true: np.ndarray, p_pred: np.ndarray) -> float:
    return float(
        np.mean((np.asarray(p_pred, dtype=np.float64) - np.asarray(y_true, dtype=np.float64)) ** 2)
    )


def _roc_auc(y_true: np.ndarray, scores: np.ndarray) -> float:
    y = np.asarray(y_true, dtype=int)
    s = np.asarray(scores, dtype=np.float64)
    n_pos = int(np.sum(y == 1))
    n_neg = int(np.sum(y == 0))
    if n_pos == 0 or n_neg == 0:
        raise ResearchError("ROC AUC undefined with single class")
    ranks = pd.Series(s).rank(method="average").to_numpy(dtype=np.float64)
    return float((float(np.sum(ranks[y == 1])) - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg))


def frozen_breakout_channel_12(tape: Tape5m, bar_idx: int, side: int) -> tuple[Decimal, Decimal]:
    """Compute exact frozen prior-12 completed 4H breakout channel ``[t_0 - 52H, t_0 - 4H)`` before T0.

    Note: ``L3Signal.ch12_high/ch12_low`` includes bar ``T0`` (for X2 partial-TP resistance);
    M1_COMP_BO_Q40 breaks strictly outside the *prior* 12 completed 4H highs/lows strictly before T0.
    """
    k_t0_open = bar_idx - 48
    k_prior12_open = k_t0_open - 12 * 48
    if k_prior12_open < 0:
        raise ResearchError(
            f"Insufficient 5m warmup bars for prior-12 4H channel at bar_idx={bar_idx}"
        )
    ch_high = to_dec(float(np.max(tape.high[k_prior12_open:k_t0_open])))
    ch_low = to_dec(float(np.min(tape.low[k_prior12_open:k_t0_open])))
    sig_close = to_dec(tape.close[bar_idx - 1])
    if (side == 1 and sig_close <= ch_high) or (side == -1 and sig_close >= ch_low):
        raise ResearchError(
            f"Prior-12 breakout channel invariant failed at bar_idx={bar_idx} side={side}: "
            f"sig_close={sig_close}, prior12=[{ch_low}, {ch_high}]"
        )
    return ch_high, ch_low


def _spearman_corr(x: np.ndarray, y: np.ndarray) -> float | None:
    xa = np.asarray(x, dtype=np.float64)
    ya = np.asarray(y, dtype=np.float64)
    valid = np.isfinite(xa) & np.isfinite(ya)
    if int(np.sum(valid)) < 3:
        return None
    rx = pd.Series(xa[valid]).rank(method="average").to_numpy(dtype=np.float64)
    ry = pd.Series(ya[valid]).rank(method="average").to_numpy(dtype=np.float64)
    sx = float(np.std(rx))
    sy = float(np.std(ry))
    if sx <= 1e-12 or sy <= 1e-12:
        return None
    return float(np.corrcoef(rx, ry)[0, 1])


# ---------------------------------------------------------------------------
# 1. Causal Pre-Action State Extraction from P & Forked L2 Batch Evaluator
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ClockPreState:
    """Exact causal pre-action portfolio state of P right before decision clock ``t``."""

    clock_ms: int
    pre_nav: Decimal
    held: Exposure
    busy_assets: frozenset[str]
    batch_signals: dict[str, L3Signal]
    raw_batch: int
    same_side_by_asset: dict[str, int]


@exact
def extract_p_clock_prestates(
    tapes: dict[str, Tape5m],
    p_signals: dict[str, list[L3Signal]],
    p_run: PortfolioResult,
    *,
    start_ms: int = OOS_START_MS,
) -> dict[int, ClockPreState]:
    """Reconstruct exact causal pre-action state (pre_nav, held Exposure, busy) at every signal clock."""
    schedule: dict[int, dict[str, L3Signal]] = defaultdict(dict)
    for a, sigs in p_signals.items():
        for sig in sigs:
            schedule[int(sig.decision_ms)][a] = sig

    # Map P filled trades by (clock_ms, asset) so we replay P's exact postings without re-pricing
    p_trades_by_key: dict[tuple[int, str], Trade] = {
        (int(tr.episode.decision_ms), tr.episode.asset): tr
        for tr in p_run.trades
        if tr.episode.filled
    }

    events: list[tuple[int, str, int, Decimal, Decimal]] = []
    busy: dict[str, Trade] = {}
    quantities: dict[str, Decimal] = defaultdict(lambda: ZERO)
    cash = INITIAL
    states: dict[int, ClockPreState] = {}

    for t in sorted(schedule):
        slot = (t - start_ms) // MS_5M * PHASES
        while events and events[0][0] < slot:
            _, a, _, dc, dq = heappop(events)
            cash += dc
            quantities[a] += dq
        busy = {a: tr for a, tr in busy.items() if tr.episode.free_decision_ms > t}

        nav, held = _compute_4h_marked_exposure(t, cash, quantities, busy, tapes)
        batch = dict(sorted(schedule[t].items()))
        side_counts: dict[int, int] = defaultdict(int)
        for s in batch.values():
            side_counts[s.side] += 1

        states[t] = ClockPreState(
            clock_ms=t,
            pre_nav=nav,
            held=held,
            busy_assets=frozenset(busy.keys()),
            batch_signals=batch,
            raw_batch=len(batch),
            same_side_by_asset={a: side_counts[s.side] for a, s in batch.items()},
        )

        # Advance P's own filled trades at clock t
        for a in sorted(batch):
            tr = p_trades_by_key.get((t, a))
            if tr is not None:
                busy[a] = tr
                for j, (at, dc, dq) in enumerate(tr.postings):
                    heappush(events, (at, a, j, dc, dq))

    return states


@dataclass(frozen=True)
class ForkedOppOutcome:
    """Exact paired L2 outcome for one originating opportunity (zero when abstained/blocked)."""

    symbol: str
    origin_ms: int
    side: int
    filled: bool
    status: str  # ADMITTED | CLIPPED | BLOCKED | EXPIRED_*
    reasons: tuple[str, ...]
    pre_nav: float
    base_mod_unit_usdt: float
    requested_risk: float
    allocated_risk: float
    committed_risk_usdt: float
    net_usdt: float
    gross_usdt: float
    fees_usdt: float
    impact_usdt: float
    funding_usdt: float
    turnover_usdt: float
    holding_ms: int
    margin_ms: float
    net_r_mod: float  # net_usdt / (pre_nav * 0.0175) — common portfolio-NAV R denominator
    net_r_trade: float  # net_usdt / committed_risk_usdt (0.0 if unfilled)
    exit_reason: str
    entry_ref_px: float | None = None
    first_fill_ms: int | None = None
    resolution_ms: int | None = None


def _zero_opp_outcome(
    *,
    symbol: str,
    origin_ms: int,
    side: int,
    status: str,
    reasons: tuple[str, ...],
    pre_nav: Decimal,
    requested_risk: Decimal,
    allocated_risk: Decimal = ZERO,
) -> ForkedOppOutcome:
    base_unit = pre_nav * _MOD_UNIT
    return ForkedOppOutcome(
        symbol=symbol,
        origin_ms=origin_ms,
        side=side,
        filled=False,
        status=status,
        reasons=reasons,
        pre_nav=float(pre_nav),
        base_mod_unit_usdt=float(base_unit),
        requested_risk=float(requested_risk),
        allocated_risk=float(allocated_risk),
        committed_risk_usdt=0.0,
        net_usdt=0.0,
        gross_usdt=0.0,
        fees_usdt=0.0,
        impact_usdt=0.0,
        funding_usdt=0.0,
        turnover_usdt=0.0,
        holding_ms=0,
        margin_ms=0.0,
        net_r_mod=0.0,
        net_r_trade=0.0,
        exit_reason=status,
    )


@exact
def evaluate_sizing_arm_forked_l2(
    tapes: dict[str, Tape5m],
    prestates: dict[int, ClockPreState],
    target_risk_by_key: dict[tuple[str, int, int], Decimal],
    *,
    adverse: bool,
    spec: PortfolioRiskSpec = TIERS["PORT_MOD_175"],
    pinned_ceilings: dict[tuple[str, int, int], tuple[str, Decimal, tuple[str, ...]]] | None = None,
) -> tuple[
    dict[tuple[str, int, int], ForkedOppOutcome],
    dict[tuple[str, int, int], tuple[str, Decimal, tuple[str, ...]]],
]:
    """Fork every P decision clock with causal pre-action state, run exact ``allocate_batch`` & price."""
    paths = {a: make_short72_paths(a)[int(adverse)] for a in tapes}
    outcomes: dict[tuple[str, int, int], ForkedOppOutcome] = {}
    ceilings_out: dict[tuple[str, int, int], tuple[str, Decimal, tuple[str, ...]]] = {}

    for t in sorted(prestates):
        st = prestates[t]
        nav = st.pre_nav
        base_unit = nav * _MOD_UNIT
        tickets: dict[str, Any] = {}
        req_map: dict[str, Decimal] = {}

        for a, sig in sorted(st.batch_signals.items()):
            key = (a, t, int(sig.side))
            target = target_risk_by_key[key]
            req_map[a] = target
            if a in st.busy_assets:
                outcomes[key] = _zero_opp_outcome(
                    symbol=a,
                    origin_ms=t,
                    side=sig.side,
                    status="BLOCKED",
                    reasons=("SAME_SYMBOL",),
                    pre_nav=nav,
                    requested_risk=target,
                )
                ceilings_out[key] = ("BLOCKED", ZERO, ("SAME_SYMBOL",))
                continue
            if target <= ZERO:
                outcomes[key] = _zero_opp_outcome(
                    symbol=a,
                    origin_ms=t,
                    side=sig.side,
                    status="BLOCKED",
                    reasons=("ABSTAIN",),
                    pre_nav=nav,
                    requested_risk=target,
                )
                ceilings_out[key] = ("BLOCKED", ZERO, ("ABSTAIN",))
                continue
            ticket, _reason = prepare(tapes[a], sig, paths[a], nav, target, "A")
            if ticket is None:
                outcomes[key] = _zero_opp_outcome(
                    symbol=a,
                    origin_ms=t,
                    side=sig.side,
                    status="BLOCKED",
                    reasons=("CAPACITY",),
                    pre_nav=nav,
                    requested_risk=target,
                )
                ceilings_out[key] = ("BLOCKED", ZERO, ("CAPACITY",))
                continue
            if pinned_ceilings is not None:
                ref_status, ref_ceil, ref_reasons = pinned_ceilings[key]
                if ref_status == "BLOCKED":
                    outcomes[key] = _zero_opp_outcome(
                        symbol=a,
                        origin_ms=t,
                        side=sig.side,
                        status="BLOCKED",
                        reasons=ref_reasons,
                        pre_nav=nav,
                        requested_risk=target,
                    )
                    ceilings_out[key] = (ref_status, ZERO, ref_reasons)
                    continue
                ticket = replace(
                    ticket,
                    request=replace(
                        ticket.request,
                        target=ref_ceil,
                        minimum=max(ticket.request.minimum, FLOOR * target),
                    ),
                )
            tickets[a] = replace(ticket, path=paths[a])

        grants = allocate_batch(spec, st.held, {a: v.request for a, v in tickets.items()})
        admit = {a: g.risk for a, g in grants.items() if g.risk}
        projected = Exposure(
            st.held.gross_a + sum(v for a, v in admit.items() if tickets[a].request.sleeve == "A"),
            st.held.gross + sum(admit.values()),
            st.held.signed + sum(tickets[a].signal.side * v for a, v in admit.items()),
            st.held.leverage
            + sum(tickets[a].request.leverage_per_risk * v for a, v in admit.items()),
        )
        if admit and (
            projected.gross_a > spec.sleeve_a_gross_cap
            or projected.gross > spec.combined_ab_gross_cap
            or abs(projected.signed) > spec.net_same_dir_cap
            or projected.leverage > spec.max_gross_leverage
        ):
            raise ResearchError(f"B1 forked L2 admission cap violation at {t}: {projected}")

        for a, ticket in tickets.items():
            sig = ticket.signal
            key = (a, t, int(sig.side))
            grant = grants[a]
            target = req_map[a]
            reasons = list(grant.reasons)
            if pinned_ceilings is not None:
                reasons = list(dict.fromkeys(list(pinned_ceilings[key][2]) + reasons))
            if not grant.risk:
                outcomes[key] = _zero_opp_outcome(
                    symbol=a,
                    origin_ms=t,
                    side=sig.side,
                    status="BLOCKED",
                    reasons=tuple(reasons),
                    pre_nav=nav,
                    requested_risk=target,
                    allocated_risk=ZERO,
                )
                ceilings_out[key] = ("BLOCKED", ZERO, tuple(reasons))
                continue

            path, tape = ticket.path, tapes[a]
            qty = (grant.risk / ticket.request.step).to_integral_value() * path.filters.resolve(
                t
            ).lot_step
            cap = tape.bar_capacity(
                sig.bar_idx + 1, lot=path.terms.lot, capacity_fraction=path.config.capacity_fraction
            )
            if not cap:
                cap = tape.bar_capacity(
                    sig.bar_idx + 2,
                    lot=path.terms.lot,
                    capacity_fraction=path.config.capacity_fraction,
                )
            if cap * ticket.unit < FLOOR * target * nav:
                reasons.append("CAPACITY")
                outcomes[key] = _zero_opp_outcome(
                    symbol=a,
                    origin_ms=t,
                    side=sig.side,
                    status="BLOCKED",
                    reasons=tuple(dict.fromkeys(reasons)),
                    pre_nav=nav,
                    requested_risk=target,
                    allocated_risk=grant.risk,
                )
                ceilings_out[key] = ("BLOCKED", ZERO, tuple(dict.fromkeys(reasons)))
                continue

            ep = ticket.price(tape, qty)
            if (
                ep.unresolved_tail
                or ep.resolution_ms >= DEV_CUTOFF_MS
                or ep.resolution_ms - t > PURGE_72H_MS
                or ep.exit_reason == "FORCED"
            ):
                raise ResearchError(f"Unsafe B1 L2 execution tail {a} {t}")
            if ep.filled_qty < qty:
                reasons.append("CAPACITY")
            status = "BLOCKED"
            if ep.filled:
                status = "CLIPPED" if reasons else "ADMITTED"
            committed = ticket.unit * ep.filled_qty
            net_r_mod = float(ep.net_usdt / base_unit) if base_unit > ZERO else 0.0
            net_r_trade = float(ep.net_usdt / committed) if committed > ZERO else 0.0
            outcomes[key] = ForkedOppOutcome(
                symbol=a,
                origin_ms=t,
                side=sig.side,
                filled=bool(ep.filled),
                status=status,
                reasons=tuple(dict.fromkeys(reasons)),
                pre_nav=float(nav),
                base_mod_unit_usdt=float(base_unit),
                requested_risk=float(target),
                allocated_risk=float(grant.risk),
                committed_risk_usdt=float(committed),
                net_usdt=float(ep.net_usdt),
                gross_usdt=float(ep.gross_usdt),
                fees_usdt=float(ep.fees_usdt),
                impact_usdt=float(ep.impact_usdt),
                funding_usdt=float(ep.funding_usdt),
                turnover_usdt=float(ep.turnover_usdt),
                holding_ms=int(ep.holding_ms),
                margin_ms=float(ep.margin_ms),
                net_r_mod=net_r_mod,
                net_r_trade=net_r_trade,
                exit_reason=str(ep.exit_reason),
                entry_ref_px=float(ep.entry_vwap) if ep.entry_vwap is not None else None,
                first_fill_ms=int(ep.first_fill_ms) if ep.first_fill_ms is not None else None,
                resolution_ms=int(ep.resolution_ms),
            )
            ceilings_out[key] = (status, grant.ceiling, tuple(dict.fromkeys(reasons)))

    return outcomes, ceilings_out


# ---------------------------------------------------------------------------
# 2. Causal Feature Table (15 Specified Features) + Audits
# ---------------------------------------------------------------------------


def build_b1_feature_table(
    mapping_df: pd.DataFrame,
    tapes: dict[str, Tape5m],
    baseline: dict[str, list[L3Signal]],
    *,
    mech_dir: Path = BASE_MECH_DIR,
    f4_dir: Path = BASE_F4_DIR,
    pilot_dir: Path = PILOT_DIR,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Build strictly causal t_0 feature matrix (FCOLS15) and y_4h target across all 1,016 signals."""
    sig_lookup: dict[tuple[str, int, int], L3Signal] = {
        (a, int(s.decision_ms), int(s.side)): s for a, sigs in baseline.items() for s in sigs
    }

    mech_maps: dict[str, dict[int, dict[str, Any]]] = {}
    f4_maps: dict[str, dict[int, dict[str, Any]]] = {}
    max_mech_lag = -(10**18)
    max_f4_lag = -(10**18)
    max_tape_lag = -(10**18)

    for sym in ASSETS:
        with gzip.open(mech_dir / f"features_{sym}_4h.json.gz", "rt", encoding="utf-8") as fh:
            rows = json.load(fh)["rows"]
        m_sym: dict[int, dict[str, Any]] = {}
        for r in rows:
            dms = int(r["decision_ms"])
            ams = int(r["feature_available_ms"])
            if ams > dms:
                raise LookaheadError(f"MECH feature_available_ms > decision_ms on {sym} {dms}")
            m_sym[dms] = r
        mech_maps[sym] = m_sym

        f4_df = pq.ParquetFile(f4_dir / f"{sym}.parquet").read().to_pandas()
        if (f4_df["available_ms"] > f4_df["decision_ms"]).any():
            raise LookaheadError(f"F4 available_ms > decision_ms on {sym}")
        if (f4_df["decision_ms"] >= DEV_CUTOFF_MS).any() or (
            f4_df["close_ms"] >= DEV_CUTOFF_MS
        ).any():
            raise LookaheadError(f"F4 cache reaches Holdout on {sym}")
        f4_maps[sym] = {int(r["decision_ms"]): r for r in f4_df.to_dict(orient="records")}

    records: list[dict[str, Any]] = []
    zero_range_count = 0
    missing_vol_med_count = 0

    for row in mapping_df.itertuples(index=False):
        sym = str(row.symbol)
        oms = int(row.origin_ms)
        side = int(row.side)
        sig = sig_lookup[(sym, oms, side)]
        tape = tapes[sym]

        k_sig = int(sig.bar_idx)
        # Verify strictly completed 5m bars before origin_ms: bar k_sig-1 closes at origin_ms
        last_close_used = int(tape.time[k_sig - 1]) + MS_5M
        if last_close_used > oms:
            raise LookaheadError(f"5m tape causality breach on {sym} {oms}")
        max_tape_lag = max(max_tape_lag, last_close_used - oms)

        # Aggregate 12 completed 4H bars in [oms - 48H, oms)
        k_start = k_sig - 12 * 48
        if k_start < 0:
            raise ResearchError(f"Insufficient 5m warmup bars before {sym} {oms}")
        vols: list[float] = []
        t0_bar: tuple[float, float, float, float, float] | None = None
        for b in range(12):
            b0 = k_start + b * 48
            b1 = b0 + 48
            bv = float(np.sum(tape.volume[b0:b1]))
            if bv > 0.0:
                vols.append(bv)
            if b == 11:
                t0_bar = (
                    float(tape.open[b0]),
                    float(np.max(tape.high[b0:b1])),
                    float(np.min(tape.low[b0:b1])),
                    float(tape.close[b1 - 1]),
                    bv,
                )
        assert t0_bar is not None
        o_px, h_px, l_px, c_px, v_px = t0_bar
        rng_raw = h_px - l_px
        counter_wick_px = (h_px - c_px) if side == 1 else (c_px - l_px)
        abs_body_px = abs(c_px - o_px)

        if rng_raw <= 0.0:
            zero_range_count += 1
            t0_cw = float("nan")
            t0_br = float("nan")
        else:
            t0_cw = counter_wick_px / rng_raw
            t0_br = ((c_px - o_px) * side) / rng_raw

        # Frozen diagnostic variant preserves max(rng, 1e-12) and med_v fallback=1.0
        rng_frozen = max(rng_raw, 1e-12)
        t0_cw_frozen = counter_wick_px / rng_frozen
        t0_br_frozen = ((c_px - o_px) * side) / rng_frozen

        if vols:
            med_v = float(np.median(vols))
            t0_vr = v_px / med_v if med_v > 0.0 else float("nan")
            t0_vr_frozen = v_px / med_v if med_v > 0.0 else 1.0
        else:
            missing_vol_med_count += 1
            t0_vr = float("nan")
            t0_vr_frozen = 1.0

        mr = mech_maps[sym][oms]
        f4 = f4_maps[sym][oms]
        max_mech_lag = max(max_mech_lag, int(mr["feature_available_ms"]) - oms)
        max_f4_lag = max(max_f4_lag, int(f4["available_ms"]) - oms)
        mf = mr["features"]

        def _fval(d: dict[str, Any], k: str) -> float:
            v = d.get(k)
            if v is None:
                return float("nan")
            fv = float(v)
            return fv if np.isfinite(fv) else float("nan")

        # Strict signed 4H market progress target (matures at origin_ms + 4H, zero PnL target!)
        k_4h_close = k_sig + 47
        y4h_mat_ms = int(tape.time[k_4h_close]) + MS_5M
        if y4h_mat_ms != oms + MS_4H or y4h_mat_ms >= DEV_CUTOFF_MS:
            raise LookaheadError(f"4H target alignment or Holdout violation on {sym} {oms}")
        c_4h = float(tape.close[k_4h_close])
        atr_f = float(sig.atr_4h)
        ret_4h_signed = side * (c_4h - c_px)
        ret_4h_atr = ret_4h_signed / atr_f if atr_f > 0.0 else float("nan")
        y_4h_pos = int(ret_4h_signed > 0.0)

        prior12_h, prior12_l = frozen_breakout_channel_12(tape, k_sig, side)
        records.append(
            {
                "symbol": sym,
                "origin_ms": oms,
                "side": side,
                "sync_batch": float(row.same_side_batch),
                "t0_counter_wick": t0_cw,
                "t0_body_ratio": t0_br,
                "t0_vol_rel": t0_vr,
                "t0_counter_wick_frozen": t0_cw_frozen,
                "t0_body_ratio_frozen": t0_br_frozen,
                "t0_vol_rel_frozen": t0_vr_frozen,
                "t0_counter_wick_px": counter_wick_px,
                "t0_abs_body_px": abs_body_px,
                "is_rejection_bar": bool(counter_wick_px > abs_body_px),
                "prior_atr_rank": _fval(mf, "m1_prior_atr_4h_pct_rank"),
                "comp_score": _fval(mf, "m1_prior_comp_score"),
                "range_exp": _fval(mf, "m1_range_expansion_4h"),
                "ema_stretch_signed": _fval(mf, "g_t_ema_stretch_4h_atr") * side,
                "er_4h": _fval(mf, "g_t_er_4h"),
                "spot_perp_signed": _fval(f4, "f1_spot_minus_perp_flow_3d_z") * side,
                "taker_imb_signed": _fval(f4, "taker_buy_imbalance") * side,
                "cvd_signed": _fval(f4, "cvd_quote_norm_20") * side,
                "funding_3d_signed": _fval(f4, "f2_cum_settled_funding_3d_bps") * side,
                "prem_dev_signed": _fval(f4, "f2_premium_vs_funding_dev_z") * side,
                "breadth_signed": _fval(f4, "f3_universe_dir_breadth_7d") * side,
                "y_4h_pos": y_4h_pos,
                "ret_4h_atr": ret_4h_atr,
                "y_4h_maturity_ms": y4h_mat_ms,
                "signal_close_f": c_px,
                "prior12_high_f": float(prior12_h),
                "prior12_low_f": float(prior12_l),
                "atr_4h_f": atr_f,
            }
        )

    feat_df = mapping_df.merge(
        pd.DataFrame(records),
        on=["symbol", "origin_ms", "side"],
        how="inner",
        validate="one_to_one",
    )
    if len(feat_df) != len(mapping_df):
        raise ResearchError("B1 feature join dropped rows")

    # Missingness audit across FCOLS15
    nan_by_feat = {c: int(feat_df[c].isna().sum()) for c in FCOLS15}
    any_missing_15 = int(feat_df[list(FCOLS15)].isna().any(axis=1).sum())

    # Audit original ATR4H% fingerprint from pilot_score_report.json
    atr_fingerprint_audit: dict[str, Any] = {
        "m1_atr_4h_pct_in_fcols15": "m1_atr_4h_pct" in FCOLS15,
        "future_pack_stripping_required": [
            "m1_atr_4h_pct",
            "raw_price",
            "date_year",
            "asset_identity",
        ],
    }
    psr_path = pilot_dir / "pilot_score_report.json"
    if psr_path.is_file():
        g0 = json.loads(psr_path.read_text(encoding="utf-8")).get("G0_leakage_audit", {})
        atr_fingerprint_audit.update(
            {
                "pilot_g0_n": g0.get("n"),
                "pilot_g0_asset_hits": g0.get("asset_hits"),
                "pilot_g0_asset_acc": g0.get("asset_acc"),
                "pilot_g0_asset_binom_p": g0.get("asset_binom_p_ge"),
                "pilot_g0_year_hits": g0.get("year_hits"),
                "pilot_g0_can_identify_yes": g0.get("can_identify_yes"),
                "flag": (
                    "CONFIRMED_ATR4H_ASSET_FINGERPRINT_20_OF_30_ZERO_EVENT_RECALL: "
                    "m1_atr_4h_pct excluded from FCOLS15; strip absolute ATR%, price, date, "
                    "and identity from any future teacher pack."
                ),
            }
        )

    audit = {
        "rows": len(feat_df),
        "as_of_join_audit": {
            "max_mech_available_minus_origin_ms": int(max_mech_lag),
            "max_f4_available_minus_origin_ms": int(max_f4_lag),
            "max_5m_close_minus_origin_ms": int(max_tape_lag),
            "zero_lookahead_verified": max_mech_lag <= 0 and max_f4_lag <= 0 and max_tape_lag <= 0,
        },
        "signed_direction_audit": {
            "signed_features_15": list(SIGNED_FEATURES_15),
            "t0_body_ratio_signed": True,
            "t0_counter_wick_side_aware": True,
            "long_count": int((feat_df["side"] == 1).sum()),
            "short_count": int((feat_df["side"] == -1).sum()),
        },
        "missingness_audit": {
            "zero_range_4h_bars": zero_range_count,
            "missing_median_vol_bars": missing_vol_med_count,
            "nan_counts_fcols15": nan_by_feat,
            "rows_with_any_missing_fcols15": any_missing_15,
            "p_fallback_on_missing_predictor": True,
        },
        "atr_fingerprint_audit": atr_fingerprint_audit,
        "rejection_bar_count": int(feat_df["is_rejection_bar"].sum()),
        "rejection_bar_in_p_count": int((feat_df["is_rejection_bar"] & feat_df["in_p_871"]).sum()),
    }
    return feat_df, audit


# ---------------------------------------------------------------------------
# 3. L1 Predictive Diagnostics (Strict Separation from L2 Economics)
# ---------------------------------------------------------------------------


def _ece_quantile(y_true: np.ndarray, p_pred: np.ndarray, n_bins: int = 5) -> float | None:
    if len(y_true) < n_bins:
        return None
    edges = np.quantile(p_pred, np.linspace(0.0, 1.0, n_bins + 1))
    edges[0] -= 1e-9
    edges[-1] += 1e-9
    ece = 0.0
    n = len(y_true)
    for b in range(n_bins):
        mask = (p_pred > edges[b]) & (p_pred <= edges[b + 1])
        if np.any(mask):
            ece += (float(np.sum(mask)) / n) * abs(
                float(np.mean(y_true[mask])) - float(np.mean(p_pred[mask]))
            )
    return float(ece)


def _calibration_slope_intercept(
    y_true: np.ndarray, p_pred: np.ndarray
) -> tuple[float | None, float | None]:
    if len(y_true) < 10 or len(np.unique(y_true)) < 2:
        return None, None
    p_clip = np.clip(p_pred, 1e-6, 1.0 - 1e-6)
    logit_p = np.log(p_clip / (1.0 - p_clip)).reshape(-1, 1)
    if float(np.std(logit_p)) < 1e-10:
        return None, None
    lr = _NumpyL2Logistic.fit(logit_p, y_true.astype(int), c_reg=1e6)
    return float(lr.coef_[0, 0]), float(lr.intercept_[0])


def compute_l1_market_metrics(
    y_true: np.ndarray,
    ret_4h_atr: np.ndarray,
    score_raw: np.ndarray,
    prob_cal: np.ndarray,
    hi_mask: np.ndarray,
    sync_ge2_mask: np.ndarray,
) -> dict[str, Any]:
    """Compute strictly L1 market predictability metrics (zero PnL targets/outcomes)."""
    valid = np.isfinite(score_raw) & np.isfinite(prob_cal) & np.isfinite(ret_4h_atr)
    y = y_true[valid].astype(float)
    r4 = ret_4h_atr[valid].astype(float)
    sc = score_raw[valid].astype(float)
    pr = np.clip(prob_cal[valid].astype(float), 1e-6, 1.0 - 1e-6)
    hi = hi_mask[valid]
    s2 = sync_ge2_mask[valid]
    if len(y) == 0:
        return {"n": 0}

    base_rate = float(np.mean(y))
    brier = _brier_score(y, pr)
    brier_base = float(base_rate * (1.0 - base_rate))
    auc = _roc_auc(y, sc) if len(np.unique(y)) == 2 and np.std(sc) > 1e-12 else None
    sp_4h = _spearman_corr(sc, r4)
    slope, intercept = _calibration_slope_intercept(y, pr)

    rest_s2 = s2 & (~hi)
    return {
        "n": len(y),
        "base_rate_y4h_pos": base_rate,
        "brier": brier,
        "brier_skill_vs_base_rate": float(1.0 - brier / brier_base) if brier_base > 0 else None,
        "ece_5bin": _ece_quantile(y, pr, 5),
        "calibration_slope": slope,
        "calibration_intercept": intercept,
        "auc_y4h_pos": auc,
        "spearman_ret_4h_atr": sp_4h,
        "hi_n": int(np.sum(hi)),
        "hi_precision_y4h_pos": float(np.mean(y[hi])) if np.any(hi) else None,
        "hi_mean_ret_4h_atr": float(np.mean(r4[hi])) if np.any(hi) else None,
        "rest_sync_ge2_n": int(np.sum(rest_s2)),
        "rest_sync_ge2_precision_y4h_pos": float(np.mean(y[rest_s2])) if np.any(rest_s2) else None,
        "rest_sync_ge2_mean_ret_4h_atr": float(np.mean(r4[rest_s2])) if np.any(rest_s2) else None,
    }


def _fit_train_platt(score_tr: np.ndarray, y_tr: np.ndarray) -> tuple[float, float]:
    """Fit 1D logistic calibration on training fold ONLY to map continuous scores to P(y_4h=1)."""
    valid = np.isfinite(score_tr) & np.isfinite(y_tr)
    s = score_tr[valid].astype(float)
    y = y_tr[valid].astype(int)
    if len(s) < 5 or len(np.unique(y)) < 2 or float(np.std(s)) < 1e-12:
        p = float(np.clip(np.mean(y) if len(y) else 0.5, 1e-4, 1.0 - 1e-4))
        return 0.0, float(math.log(p / (1.0 - p)))
    lr = _NumpyL2Logistic.fit(s.reshape(-1, 1), y, c_reg=1.0)
    return float(lr.coef_[0, 0]), float(lr.intercept_[0])


def _apply_platt(score: np.ndarray, coef: float, intercept: float) -> np.ndarray:
    eta = np.clip(intercept + coef * score, -35.0, 35.0)
    return 1.0 / (1.0 + np.exp(-eta))


# ---------------------------------------------------------------------------
# 4. Arm D (Frozen Diagnostic + Forward Causal Refit + Warm-Up Diagnostics)
# ---------------------------------------------------------------------------


def _teacher_signed_target(verdicts: pd.Series, conf: pd.Series) -> np.ndarray:
    v = verdicts.astype(str).to_numpy()
    c = conf.to_numpy(dtype=float)
    return np.where(v == "PASS", c, np.where(v == "FAIL", -c, 0.0))


def evaluate_d_frozen_reconciliation(
    feat_df: pd.DataFrame,
    *,
    pilot_dir: Path = PILOT_DIR,
    wave1_dir: Path = WAVE1_DIR,
) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    """Verify frozen dual score & HI membership on old 689/889 rows (preserving zero-fill ONLY here)."""
    frozen_path = pilot_dir / "frozen_distill_models_v1.json"
    frozen = json.loads(frozen_path.read_text(encoding="utf-8"))
    sc_mean = frozen["scaler_15"]["mean"]
    sc_std = frozen["scaler_15"]["std"]
    model = frozen["frozen_linear_models"]["ens_dual_family_50_50"]
    weights = model["weights_on_std_15"]
    intercept = float(model["intercept"])
    thr = float(model["threshold_top11pct"])

    # Preserve original zero-fill transform ONLY for frozen diagnostic reconciliation
    col_map = {
        "t0_counter_wick": "t0_counter_wick_frozen",
        "t0_body_ratio": "t0_body_ratio_frozen",
        "t0_vol_rel": "t0_vol_rel_frozen",
    }
    x_raw = np.column_stack(
        [feat_df[col_map.get(c, c)].fillna(0.0).to_numpy(dtype=np.float64) for c in FCOLS15]
    )
    mu_vec = np.array([float(sc_mean[c]) for c in FCOLS15], dtype=np.float64)
    sd_vec = np.array([float(sc_std[c]) for c in FCOLS15], dtype=np.float64)
    w_vec = np.array([float(weights[c]) for c in FCOLS15], dtype=np.float64)
    scores_all = ((x_raw - mu_vec) / sd_vec) @ w_vec + intercept
    hi_all = (scores_all >= thr) & (feat_df["same_side_batch"].to_numpy(dtype=int) >= 2)

    # Reconcile on W1 fixed origins: 689 remaining & all 889 separately
    diag_df = pq.read_table(wave1_dir / "path_diagnostics.parquet").to_pandas()
    w1_adv = diag_df[(diag_df["cost_profile"] == ADV) & (diag_df["path_kind"] == "FROZEN")][
        ["origin_id", "net_r"]
    ].rename(columns={"origin_id": "w1_origin_id", "net_r": "w1_adv_net_r"})
    w1_base = diag_df[(diag_df["cost_profile"] == BASE) & (diag_df["path_kind"] == "FROZEN")][
        ["origin_id", "net_r"]
    ].rename(columns={"origin_id": "w1_origin_id", "net_r": "w1_base_net_r"})

    sub = feat_df[feat_df["in_w1_889"]].copy()
    sub["frozen_score"] = scores_all[feat_df["in_w1_889"].to_numpy()]
    sub["frozen_hi"] = hi_all[feat_df["in_w1_889"].to_numpy()]
    sub = sub.merge(w1_adv, on="w1_origin_id", how="inner").merge(
        w1_base, on="w1_origin_id", how="inner"
    )
    if len(sub) != 889:
        raise ResearchError(f"Expected 889 W1 rows for frozen D reconciliation, got {len(sub)}")

    def _reconcile_slice(df_sl: pd.DataFrame) -> dict[str, Any]:
        hi_m = df_sl["frozen_hi"].to_numpy(dtype=bool)
        s2_m = df_sl["same_side_batch"].to_numpy(dtype=int) >= 2
        rest_m = s2_m & (~hi_m)
        r_adv = df_sl["w1_adv_net_r"].to_numpy(dtype=float)
        r_base = df_sl["w1_base_net_r"].to_numpy(dtype=float)
        sc = df_sl["frozen_score"].to_numpy(dtype=float)
        w_bw = np.where(s2_m, 1.0, 0.5)
        w_ov4 = np.where(hi_m, 1.25, np.where(s2_m, 1.0, 0.5))
        return {
            "n": len(df_sl),
            "hi_n": int(np.sum(hi_m)),
            "hi_adv_mean_r": float(np.mean(r_adv[hi_m])) if np.any(hi_m) else None,
            "hi_base_mean_r": float(np.mean(r_base[hi_m])) if np.any(hi_m) else None,
            "rest_sync_ge2_adv_mean_r": float(np.mean(r_adv[rest_m])) if np.any(rest_m) else None,
            "spearman_adv_net_r": _spearman_corr(sc, r_adv),
            "batch_weighted_adv_mean_r": float(np.sum(w_bw * r_adv) / np.sum(w_bw)),
            "ov4_weighted_adv_mean_r": float(np.sum(w_ov4 * r_adv) / np.sum(w_ov4)),
            "batch_weighted_adv_sum_r": float(np.sum(w_bw * r_adv)),
            "ov4_weighted_adv_sum_r": float(np.sum(w_ov4 * r_adv)),
        }

    rem689 = _reconcile_slice(sub[sub["in_rem_689"]])
    all889 = _reconcile_slice(sub)

    ref689 = frozen["blind_689_simplified_compounding_results"]["ens_dual_family_50_50"]
    expected_hi_n = int(ref689["hi_slice"]["n"])
    expected_hi_mean = float(ref689["hi_slice"]["mean_adv_r"])
    expected_spearman = float(ref689["spearman_689"])

    if rem689["hi_n"] != expected_hi_n:
        raise ResearchError(f"Frozen D 689 HI count mismatch: {rem689['hi_n']} != {expected_hi_n}")
    if abs(rem689["hi_adv_mean_r"] - expected_hi_mean) > 1e-9:
        raise ResearchError(
            f"Frozen D 689 HI mean R mismatch: {rem689['hi_adv_mean_r']} != {expected_hi_mean}"
        )
    if abs(rem689["spearman_adv_net_r"] - expected_spearman) > 1e-9:
        raise ResearchError(
            f"Frozen D 689 Spearman mismatch: {rem689['spearman_adv_net_r']} != {expected_spearman}"
        )

    return (
        scores_all,
        hi_all,
        {
            "label": "DIAGNOSTIC_ONLY_NON_CAUSAL_FROZEN",
            "frozen_model_sha256": EXPECTED_FROZEN_DISTILL_SHA256,
            "threshold": thr,
            "exact_689_reproduction_verified": True,
            "expected_689_hi_n": expected_hi_n,
            "reproduced_689": rem689,
            "reproduced_889_all": all889,
        },
    )


def fit_d_forward(
    feat_df: pd.DataFrame,
    *,
    pilot_dir: Path = PILOT_DIR,
) -> dict[str, Any]:
    """Strictly causal expanding calendar-year Ridge(alpha=20) distillation (2023 warm-up -> P)."""
    n = len(feat_df)
    oms = feat_df["origin_ms"].to_numpy(dtype=np.int64)
    in_pilot = feat_df["in_pilot_200"].to_numpy(dtype=bool)
    sol_valid = feat_df["sol_valid"].to_numpy(dtype=bool)
    sync_ge2 = feat_df["same_side_batch"].to_numpy(dtype=int) >= 2
    y_4h = feat_df["y_4h_pos"].to_numpy(dtype=int)
    ret_4h = feat_df["ret_4h_atr"].to_numpy(dtype=float)

    x_all = feat_df[list(FCOLS15)].to_numpy(dtype=np.float64)
    finite_15 = np.isfinite(x_all).all(axis=1)

    y_hyd = _teacher_signed_target(feat_df["v_hyd"], feat_df["c_hyd"])
    y_nhi = _teacher_signed_target(feat_df["v_nhi"], feat_df["c_nhi"])
    y_sol = _teacher_signed_target(feat_df["v_sol"], feat_df["c_sol"])
    v_hyd = feat_df["v_hyd"].astype(str).to_numpy()
    v_nhi = feat_df["v_nhi"].astype(str).to_numpy()
    v_sol = feat_df["v_sol"].astype(str).to_numpy()

    scores = np.full(n, np.nan, dtype=np.float64)
    prob_cal = np.full(n, np.nan, dtype=np.float64)
    hi_q89 = np.zeros(n, dtype=bool)
    hi_q85 = np.zeros(n, dtype=bool)
    hi_q90 = np.zeros(n, dtype=bool)
    missing_fallback_count = 0
    const_sync_mult = np.ones(n, dtype=np.float64)

    fold_audits: dict[str, Any] = {}
    weight_vectors: dict[str, np.ndarray] = {}
    oof_teacher_preds: dict[str, list[float]] = {"hyd": [], "nhi": [], "sol": [], "dual": []}
    oof_teacher_true: dict[str, list[float]] = {"hyd": [], "nhi": [], "sol": [], "dual": []}
    oof_teacher_pass: dict[str, list[int]] = {"hyd": [], "nhi": [], "sol": [], "dual": []}

    for fold_name, f_start, f_end in FORWARD_CALENDAR_FOLDS:
        # Strict causal purge: origin_ms + 74h10m < fold_start_ms (and maturity < fold_start_ms)
        tr_all_q40 = (oms + PURGE_72H_MS < f_start) & finite_15
        tr_mask = tr_all_q40 & in_pilot
        tr_sol_mask = tr_mask & sol_valid
        te_mask = (oms >= f_start) & (oms < f_end)
        te_valid = te_mask & finite_15
        missing_fallback_count += int(np.sum(te_mask & (~finite_15)))

        if int(np.sum(tr_mask)) < 10 or int(np.sum(tr_sol_mask)) < 10:
            raise ResearchError(f"Insufficient teacher support in D fold {fold_name}")
        # Verify zero cross-fold clock overlap
        if set(oms[tr_mask].tolist()) & set(oms[te_mask].tolist()):
            raise LookaheadError(f"Cross-fold clock overlap in D fold {fold_name}")

        scaler = _NumpyStandardScaler.fit(x_all[tr_mask])
        x_tr = scaler.transform(x_all[tr_mask])
        x_tr_sol = scaler.transform(x_all[tr_sol_mask])
        x_te = scaler.transform(x_all[te_valid])

        m_hyd = _NumpyRidge.fit(x_tr, y_hyd[tr_mask], alpha=20.0)
        m_nhi = _NumpyRidge.fit(x_tr, y_nhi[tr_mask], alpha=20.0)
        m_sol = _NumpyRidge.fit(x_tr_sol, y_sol[tr_sol_mask], alpha=20.0)

        def _z(tr_p: np.ndarray, te_p: np.ndarray) -> tuple[np.ndarray, np.ndarray, float, float]:
            mu, sd = float(np.mean(tr_p)), float(np.std(tr_p))
            sd = sd if sd > 1e-12 else 1.0
            return (tr_p - mu) / sd, (te_p - mu) / sd, mu, sd

        zh_tr, zh_te, h_mu, h_sd = _z(m_hyd.predict(x_tr), m_hyd.predict(x_te))
        zn_tr, zn_te, n_mu, n_sd = _z(m_nhi.predict(x_tr), m_nhi.predict(x_te))
        zs_tr, zs_te, s_mu, s_sd = _z(m_sol.predict(x_tr), m_sol.predict(x_te))

        dual_tr = 0.25 * zh_tr + 0.25 * zn_tr + 0.50 * zs_tr
        dual_te = 0.25 * zh_te + 0.25 * zn_te + 0.50 * zs_te

        w_dual = (
            0.25 * (m_hyd.coef_ / h_sd) + 0.25 * (m_nhi.coef_ / n_sd) + 0.50 * (m_sol.coef_ / s_sd)
        )
        weight_vectors[fold_name] = w_dual

        thr_q85 = float(np.quantile(dual_tr, 0.85))
        thr_q89 = float(np.quantile(dual_tr, 0.89))
        thr_q90 = float(np.quantile(dual_tr, 0.90))

        # Prior training mean sync uplift for CTRL_CONST_SYNC_UPLIFT (on all mature train Q40 sync>=2)
        x_tr_q40 = scaler.transform(x_all[tr_all_q40])
        dual_tr_q40 = (
            0.25 * ((m_hyd.predict(x_tr_q40) - h_mu) / h_sd)
            + 0.25 * ((m_nhi.predict(x_tr_q40) - n_mu) / n_sd)
            + 0.50 * ((m_sol.predict(x_tr_q40) - s_mu) / s_sd)
        )
        tr_q40_s2 = sync_ge2[tr_all_q40]
        f_hi_tr_s2 = float(np.mean(dual_tr_q40[tr_q40_s2] >= thr_q89)) if np.any(tr_q40_s2) else 0.0
        const_sync_mult[te_mask] = 1.0 + 0.25 * f_hi_tr_s2

        # Calibrate continuous score -> P(y_4h=1) strictly on all mature train Q40 rows
        p_coef, p_int = _fit_train_platt(dual_tr_q40, y_4h[tr_all_q40])

        scores[te_valid] = dual_te
        prob_cal[te_valid] = _apply_platt(dual_te, p_coef, p_int)
        hi_q89[te_valid] = (dual_te >= thr_q89) & sync_ge2[te_valid]
        hi_q85[te_valid] = (dual_te >= thr_q85) & sync_ge2[te_valid]
        hi_q90[te_valid] = (dual_te >= thr_q90) & sync_ge2[te_valid]

        # L1 OOF Teacher Fit on test-fold Pilot rows (strictly out-of-sample teachers!)
        te_idx = np.flatnonzero(te_valid)
        te_pilot_local = in_pilot[te_idx]
        fold_teacher: dict[str, Any] = {}
        if np.any(te_pilot_local):
            tp_idx = te_idx[te_pilot_local]
            ph_te = m_hyd.predict(x_te[te_pilot_local])
            pn_te = m_nhi.predict(x_te[te_pilot_local])
            ps_te = m_sol.predict(x_te[te_pilot_local])
            pd_te = dual_te[te_pilot_local]

            for tag, pr_v, ty_v, tv_v, sub_valid in (
                ("hyd", ph_te, y_hyd[tp_idx], v_hyd[tp_idx], np.ones(len(tp_idx), bool)),
                ("nhi", pn_te, y_nhi[tp_idx], v_nhi[tp_idx], np.ones(len(tp_idx), bool)),
                ("sol", ps_te, y_sol[tp_idx], v_sol[tp_idx], sol_valid[tp_idx]),
            ):
                p_sub = pr_v[sub_valid]
                y_sub = ty_v[sub_valid]
                pass_sub = (tv_v[sub_valid] == "PASS").astype(int)
                oof_teacher_preds[tag].extend(p_sub.tolist())
                oof_teacher_true[tag].extend(y_sub.tolist())
                oof_teacher_pass[tag].extend(pass_sub.tolist())
                fold_teacher[tag] = {
                    "n": len(p_sub),
                    "corr": (
                        float(np.corrcoef(p_sub, y_sub)[0, 1])
                        if len(p_sub) > 2 and np.std(p_sub) > 1e-12 and np.std(y_sub) > 1e-12
                        else None
                    ),
                    "pass_auc": (
                        _roc_auc(pass_sub, p_sub) if len(np.unique(pass_sub)) == 2 else None
                    ),
                }
            # Dual composite OOF vs average continuous teacher on Sol-valid rows
            sv_loc = sol_valid[tp_idx]
            if np.any(sv_loc):
                y_comp = (
                    0.25 * y_hyd[tp_idx][sv_loc]
                    + 0.25 * y_nhi[tp_idx][sv_loc]
                    + 0.50 * y_sol[tp_idx][sv_loc]
                )
                oof_teacher_preds["dual"].extend(pd_te[sv_loc].tolist())
                oof_teacher_true["dual"].extend(y_comp.tolist())
                pass_any = (
                    (v_hyd[tp_idx][sv_loc] == "PASS") & (v_sol[tp_idx][sv_loc] == "PASS")
                ).astype(int)
                oof_teacher_pass["dual"].extend(pass_any.tolist())

        fold_audits[fold_name] = {
            "train_teacher_n": int(np.sum(tr_mask)),
            "train_sol_valid_n": int(np.sum(tr_sol_mask)),
            "train_last_origin_ms": int(oms[tr_mask].max()),
            "test_opp_n": int(np.sum(te_mask)),
            "test_valid_n": int(np.sum(te_valid)),
            "thr_q85": thr_q85,
            "thr_q89": thr_q89,
            "thr_q90": thr_q90,
            "hi_n_q85": int(np.sum(hi_q85[te_mask])),
            "hi_n_q89": int(np.sum(hi_q89[te_mask])),
            "hi_n_q90": int(np.sum(hi_q90[te_mask])),
            "train_q40_sync_ge2_hi_rate": f_hi_tr_s2,
            "const_sync_mult": float(1.0 + 0.25 * f_hi_tr_s2),
            "w_dual_l2_norm": float(np.linalg.norm(w_dual)),
            "oof_teacher_fit": fold_teacher,
            "oof_market_l1": compute_l1_market_metrics(
                y_4h[te_mask],
                ret_4h[te_mask],
                scores[te_mask],
                prob_cal[te_mask],
                hi_q89[te_mask],
                sync_ge2[te_mask],
            ),
        }

    # Weight stability cosine similarity across expanding folds (2024 vs 2025 vs 2026_stub)
    def _cos(a: np.ndarray, b: np.ndarray) -> float:
        na, nb = float(np.linalg.norm(a)), float(np.linalg.norm(b))
        return float(np.dot(a, b) / (na * nb)) if na > 0 and nb > 0 else 0.0

    weight_stability = {
        "cos_2024_vs_2025": _cos(weight_vectors["2024"], weight_vectors["2025"]),
        "cos_2024_vs_2026": _cos(weight_vectors["2024"], weight_vectors["2026_stub"]),
        "cos_2025_vs_2026": _cos(weight_vectors["2025"], weight_vectors["2026_stub"]),
    }

    pooled_teacher_oof: dict[str, Any] = {}
    for tag in ("hyd", "nhi", "sol", "dual"):
        p_arr = np.asarray(oof_teacher_preds[tag], dtype=float)
        y_arr = np.asarray(oof_teacher_true[tag], dtype=float)
        pa_arr = np.asarray(oof_teacher_pass[tag], dtype=int)
        if len(p_arr) > 2:
            mse = float(np.mean((p_arr - y_arr) ** 2))
            var = float(np.var(y_arr))
            pooled_teacher_oof[tag] = {
                "n": len(p_arr),
                "corr": (
                    float(np.corrcoef(p_arr, y_arr)[0, 1])
                    if np.std(p_arr) > 1e-12 and np.std(y_arr) > 1e-12
                    else None
                ),
                "r2_skill": float(1.0 - mse / var) if var > 1e-12 else None,
                "pass_auc": _roc_auc(pa_arr, p_arr) if len(np.unique(pa_arr)) == 2 else None,
            }

    # Reference architecture_pilot_oof.json summary
    arch_ref_path = pilot_dir / "architecture_pilot_oof.json"
    arch_ref: dict[str, Any] = {}
    if arch_ref_path.is_file():
        raw_arch = json.loads(arch_ref_path.read_text(encoding="utf-8"))
        for k in ("hyd", "neon", "sol"):
            if k in raw_arch and "signed_15_20" in raw_arch[k]:
                arch_ref[k] = raw_arch[k]["signed_15_20"]

    fwd_mask = oms >= FOLD_2024_START_MS
    pooled_market_l1 = compute_l1_market_metrics(
        y_4h[fwd_mask],
        ret_4h[fwd_mask],
        scores[fwd_mask],
        prob_cal[fwd_mask],
        hi_q89[fwd_mask],
        sync_ge2[fwd_mask],
    )

    return {
        "scores": scores,
        "prob_cal": prob_cal,
        "hi_q89": hi_q89,
        "hi_q85": hi_q85,
        "hi_q90": hi_q90,
        "const_sync_mult": const_sync_mult,
        "missing_fallback_count": missing_fallback_count,
        "folds": fold_audits,
        "weight_stability": weight_stability,
        "l1_teacher_fit_oof": pooled_teacher_oof,
        "l1_teacher_fit_pilot_reference": arch_ref,
        "l1_market_fit_forward": pooled_market_l1,
    }


# ---------------------------------------------------------------------------
# 5. Arms R & F (Zero-Teacher Controls + Sync-Only + Ablations) & Arm H
# ---------------------------------------------------------------------------


def fit_r_forward(feat_df: pd.DataFrame) -> dict[str, Any]:
    """Zero-teacher direct candle-shape ranker: signed_body/range - counter_wick/range, train q89."""
    n = len(feat_df)
    oms = feat_df["origin_ms"].to_numpy(dtype=np.int64)
    sync_ge2 = feat_df["same_side_batch"].to_numpy(dtype=int) >= 2
    y_4h = feat_df["y_4h_pos"].to_numpy(dtype=int)
    ret_4h = feat_df["ret_4h_atr"].to_numpy(dtype=float)

    raw_r = feat_df["t0_body_ratio"].to_numpy(dtype=np.float64) - feat_df[
        "t0_counter_wick"
    ].to_numpy(dtype=np.float64)
    finite_r = np.isfinite(raw_r)

    scores = np.full(n, np.nan, dtype=np.float64)
    prob_cal = np.full(n, np.nan, dtype=np.float64)
    hi_q89 = np.zeros(n, dtype=bool)
    const_sync_mult = np.ones(n, dtype=np.float64)
    missing_fallback = 0
    fold_audits: dict[str, Any] = {}

    for fold_name, f_start, f_end in FORWARD_CALENDAR_FOLDS:
        tr_mask = (oms + PURGE_72H_MS < f_start) & finite_r
        te_mask = (oms >= f_start) & (oms < f_end)
        te_valid = te_mask & finite_r
        missing_fallback += int(np.sum(te_mask & (~finite_r)))

        thr_q89 = float(np.quantile(raw_r[tr_mask], 0.89))
        tr_s2 = tr_mask & sync_ge2
        f_hi_tr_s2 = float(np.mean(raw_r[tr_s2] >= thr_q89)) if np.any(tr_s2) else 0.0
        const_sync_mult[te_mask] = 1.0 + 0.25 * f_hi_tr_s2

        p_coef, p_int = _fit_train_platt(raw_r[tr_mask], y_4h[tr_mask])
        scores[te_valid] = raw_r[te_valid]
        prob_cal[te_valid] = _apply_platt(raw_r[te_valid], p_coef, p_int)
        hi_q89[te_valid] = (raw_r[te_valid] >= thr_q89) & sync_ge2[te_valid]

        fold_audits[fold_name] = {
            "train_n": int(np.sum(tr_mask)),
            "test_n": int(np.sum(te_mask)),
            "thr_q89": thr_q89,
            "hi_n": int(np.sum(hi_q89[te_mask])),
            "train_sync_ge2_hi_rate": f_hi_tr_s2,
            "const_sync_mult": float(1.0 + 0.25 * f_hi_tr_s2),
            "oof_market_l1": compute_l1_market_metrics(
                y_4h[te_mask],
                ret_4h[te_mask],
                scores[te_mask],
                prob_cal[te_mask],
                hi_q89[te_mask],
                sync_ge2[te_mask],
            ),
        }

    fwd_mask = oms >= FOLD_2024_START_MS
    return {
        "scores": scores,
        "prob_cal": prob_cal,
        "hi_q89": hi_q89,
        "const_sync_mult": const_sync_mult,
        "missing_fallback_count": missing_fallback,
        "folds": fold_audits,
        "l1_market_fit_forward": compute_l1_market_metrics(
            y_4h[fwd_mask],
            ret_4h[fwd_mask],
            scores[fwd_mask],
            prob_cal[fwd_mask],
            hi_q89[fwd_mask],
            sync_ge2[fwd_mask],
        ),
    }


def _fit_logistic_ablation(
    feat_df: pd.DataFrame,
    cols: tuple[str, ...],
) -> dict[str, Any]:
    n = len(feat_df)
    oms = feat_df["origin_ms"].to_numpy(dtype=np.int64)
    y4_mat = feat_df["y_4h_maturity_ms"].to_numpy(dtype=np.int64)
    sync_ge2 = feat_df["same_side_batch"].to_numpy(dtype=int) >= 2
    y_4h = feat_df["y_4h_pos"].to_numpy(dtype=int)
    ret_4h = feat_df["ret_4h_atr"].to_numpy(dtype=float)

    x_all = feat_df[list(cols)].to_numpy(dtype=np.float64)
    finite_x = np.isfinite(x_all).all(axis=1)

    probs = np.full(n, np.nan, dtype=np.float64)
    hi_q89 = np.zeros(n, dtype=bool)
    const_sync_mult = np.ones(n, dtype=np.float64)
    missing_fallback = 0
    fold_audits: dict[str, Any] = {}

    for fold_name, f_start, f_end in FORWARD_CALENDAR_FOLDS:
        tr_mask = (oms + PURGE_72H_MS < f_start) & (y4_mat < f_start) & finite_x
        te_mask = (oms >= f_start) & (oms < f_end)
        te_valid = te_mask & finite_x
        missing_fallback += int(np.sum(te_mask & (~finite_x)))

        if set(oms[tr_mask].tolist()) & set(oms[te_mask].tolist()):
            raise LookaheadError(f"Cross-fold clock overlap in F fold {fold_name}")

        sc = _NumpyStandardScaler.fit(x_all[tr_mask])
        x_tr = sc.transform(x_all[tr_mask])
        x_te = sc.transform(x_all[te_valid])

        clf = _NumpyL2Logistic.fit(x_tr, y_4h[tr_mask], c_reg=1.0)
        p_tr = clf.predict_proba(x_tr)[:, 1]
        p_te = clf.predict_proba(x_te)[:, 1]

        thr_q89 = float(np.quantile(p_tr, 0.89))
        tr_s2 = sync_ge2[tr_mask]
        f_hi_tr_s2 = float(np.mean(p_tr[tr_s2] >= thr_q89)) if np.any(tr_s2) else 0.0
        const_sync_mult[te_mask] = 1.0 + 0.25 * f_hi_tr_s2

        probs[te_valid] = p_te
        hi_q89[te_valid] = (p_te >= thr_q89) & sync_ge2[te_valid]

        fold_audits[fold_name] = {
            "train_n": int(np.sum(tr_mask)),
            "test_n": int(np.sum(te_mask)),
            "thr_q89": thr_q89,
            "hi_n": int(np.sum(hi_q89[te_mask])),
            "train_sync_ge2_hi_rate": f_hi_tr_s2,
            "const_sync_mult": float(1.0 + 0.25 * f_hi_tr_s2),
            "coef_std": {c: float(v) for c, v in zip(cols, clf.coef_[0], strict=True)},
            "intercept": float(clf.intercept_[0]),
            "train_l1": compute_l1_market_metrics(
                y_4h[tr_mask], ret_4h[tr_mask], p_tr, p_tr, (p_tr >= thr_q89) & tr_s2, tr_s2
            ),
            "oof_l1": compute_l1_market_metrics(
                y_4h[te_mask],
                ret_4h[te_mask],
                probs[te_mask],
                probs[te_mask],
                hi_q89[te_mask],
                sync_ge2[te_mask],
            ),
        }

    fwd_mask = oms >= FOLD_2024_START_MS
    return {
        "features": list(cols),
        "scores": probs,
        "prob_cal": probs,
        "hi_q89": hi_q89,
        "const_sync_mult": const_sync_mult,
        "missing_fallback_count": missing_fallback,
        "folds": fold_audits,
        "l1_market_fit_forward": compute_l1_market_metrics(
            y_4h[fwd_mask],
            ret_4h[fwd_mask],
            probs[fwd_mask],
            probs[fwd_mask],
            hi_q89[fwd_mask],
            sync_ge2[fwd_mask],
        ),
    }


def fit_f_forward_and_ablations(feat_df: pd.DataFrame) -> dict[str, Any]:
    """Fit F (6 standardized features, C=1, zero PnL target), sync-only control, and ablations."""
    ablations = {
        name: _fit_logistic_ablation(feat_df, cols) for name, cols in F_ABLATION_SPECS.items()
    }
    full = ablations["F_full"]
    return {
        **full,
        "ablations_l1": {
            name: {
                "features": res["features"],
                "l1_market_fit_forward": res["l1_market_fit_forward"],
                "folds": {
                    fn: {
                        "train_brier": f["train_l1"].get("brier"),
                        "oof_brier": f["oof_l1"].get("brier"),
                        "train_auc": f["train_l1"].get("auc_y4h_pos"),
                        "oof_auc": f["oof_l1"].get("auc_y4h_pos"),
                    }
                    for fn, f in res["folds"].items()
                },
            }
            for name, res in ablations.items()
        },
        "sync_only_control": ablations["F_sync_only"],
    }


def evaluate_h_conditional_gate(
    feat_df: pd.DataFrame,
    d_hi: np.ndarray,
    f_hi: np.ndarray,
) -> dict[str, Any]:
    """Causal per-fold H intersection gate strictly on earlier forward sync>=2 groups."""
    n = len(feat_df)
    oms = feat_df["origin_ms"].to_numpy(dtype=np.int64)
    y4_mat = feat_df["y_4h_maturity_ms"].to_numpy(dtype=np.int64)
    sync_ge2 = feat_df["same_side_batch"].to_numpy(dtype=int) >= 2
    y_4h = feat_df["y_4h_pos"].to_numpy(dtype=int)

    h_hi = np.zeros(n, dtype=bool)
    const_sync_mult = np.ones(n, dtype=np.float64)
    fold_gates: dict[str, Any] = {}
    any_activated = False

    for fold_name, f_start, f_end in FORWARD_CALENDAR_FOLDS:
        # Earlier forward sync>=2 groups strictly in [FOLD_2024_START_MS, f_start) with purge
        earlier = (
            (oms >= FOLD_2024_START_MS)
            & (oms + PURGE_72H_MS < f_start)
            & (y4_mat < f_start)
            & sync_ge2
        )
        te_mask = (oms >= f_start) & (oms < f_end)
        if not np.any(earlier):
            fold_gates[fold_name] = {
                "earlier_forward_sync_n": 0,
                "activated": False,
                "reason": "NO_EARLIER_FORWARD_SYNC_GROUPS_FALLBACK_BATCH",
            }
            continue

        dh = d_hi[earlier]
        fh = f_hi[earlier]
        inter = dh & fh
        ye = y_4h[earlier]

        uniq_fp_d = int(np.sum(dh & (~fh) & (ye == 0)))
        uniq_fp_f = int(np.sum(fh & (~dh) & (ye == 0)))
        prec_d = float(np.mean(ye[dh])) if np.any(dh) else None
        prec_f = float(np.mean(ye[fh])) if np.any(fh) else None
        prec_inter = float(np.mean(ye[inter])) if np.any(inter) else None

        activated = bool(
            uniq_fp_d > 0
            and uniq_fp_f > 0
            and np.any(inter)
            and prec_d is not None
            and prec_f is not None
            and prec_inter is not None
            and prec_inter > max(prec_d, prec_f) + 1e-12
        )
        if activated:
            any_activated = True
            h_hi[te_mask] = d_hi[te_mask] & f_hi[te_mask] & sync_ge2[te_mask]
            f_hi_rate = float(np.mean(inter))
            const_sync_mult[te_mask] = 1.0 + 0.25 * f_hi_rate
        fold_gates[fold_name] = {
            "earlier_forward_sync_n": int(np.sum(earlier)),
            "d_hi_n": int(np.sum(dh)),
            "f_hi_n": int(np.sum(fh)),
            "inter_n": int(np.sum(inter)),
            "unique_fp_d": uniq_fp_d,
            "unique_fp_f": uniq_fp_f,
            "prec_d": prec_d,
            "prec_f": prec_f,
            "prec_inter": prec_inter,
            "activated": activated,
            "test_hi_n": int(np.sum(h_hi[te_mask])),
        }

    return {
        "any_fold_activated": any_activated,
        "status": "ACTIVATED" if any_activated else "SKIPPED_GATE_NOT_MET",
        "hi_mask": h_hi,
        "const_sync_mult": const_sync_mult,
        "fold_gates": fold_gates,
    }


# ---------------------------------------------------------------------------
# 6. Arm E: Native lifecycle.py Rejection Entry Timing (1-Bar 5m Wait)
# ---------------------------------------------------------------------------


@dataclass
class _RejectionWaitManager(_X3ProtEpisodeManager):
    """Native lifecycle.py episode manager submitting entry at ``origin_ms + 5m`` with frozen origin cap/X3."""

    submit_ms: int = 0

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.submit_ms <= self.origin_ms:
            raise ResearchError("Rejection wait submit_ms must be > origin_ms")
        # Entry submitted at submit_ms -> activates at submit_ms + 1s -> first eligible open at submit_ms + 5m
        # -> cancel unmatched remainder at close of first eligible bar (submit_ms + 10m).
        self.first_eligible_bar_close_ms = self.submit_ms + 2 * MS_5M

    @exact
    def decide(
        self,
        now_ms: int,
        bar_close_price: Decimal,
        state: life.State,
        path: V15AssetPath,
    ) -> tuple[life.Intent | life.Cancel, ...]:
        if not self.entry_submitted:
            if now_ms != self.submit_ms:
                raise ResearchError(
                    f"Expected delayed entry submit at {self.submit_ms}, got {now_ms}"
                )
            self.entry_submitted = True
            return (
                life.Intent(
                    self.entry_key,
                    Decimal(self.side) * self.planned_qty,
                    stop=self.planned_stop,
                ),
            )
        return super().decide(now_ms, bar_close_price, state, path)


@exact
def run_episode_rejection_wait_lifecycle(
    tape: Tape5m,
    *,
    sig: L3Signal,
    path: V15AssetPath,
    cash0: Decimal,
    frozen_stop: Decimal,
    planned_qty: Decimal,
    budget: Decimal,
    max_bars_after_cap: int = 48,
) -> EpisodeResult:
    """Execute a treated rejection-wait trade natively on ``lifecycle.replay`` starting at ``origin_ms + 5m``."""
    bar_idx = int(sig.bar_idx)
    origin_ms = int(sig.decision_ms)
    submit_k = bar_idx + 1  # opens at origin_ms + 5m
    submit_ms = int(tape.time[submit_k])
    if submit_ms != origin_ms + MS_5M:
        raise ResearchError(f"Misaligned rejection wait bar at {path.asset} {origin_ms}")

    sig_close = to_dec(tape.close[bar_idx - 1])
    wait_close = to_dec(tape.close[bar_idx])
    cap_bars = sig.exit_spec.cap_hours * 12
    last_k = min(tape.n_bars - 1, bar_idx + cap_bars + max_bars_after_cap)
    hit_tape_end = last_k == tape.n_bars - 1
    last_close_ms = int(tape.time[last_k]) + MS_5M

    f_lo = int(np.searchsorted(tape.ft, submit_ms, side="right"))
    f_hi = int(np.searchsorted(tape.ft, last_close_ms, side="right"))
    funding_times = tuple(int(x) for x in tape.ft[f_lo:f_hi])

    ep_id = f"{path.asset}:{origin_ms}:{sig.side}:E_WAIT5M:{sig.exit_spec.label}"
    mgr = _RejectionWaitManager(
        asset=path.asset,
        origin_ms=origin_ms,
        side=sig.side,
        exit_spec=sig.exit_spec,  # type: ignore[arg-type]
        ep_id=ep_id,
        cash0=cash0,
        budget=budget,
        entry_atr=sig.atr_4h,
        signal_close=sig_close,
        planned_stop=frozen_stop,
        planned_qty=planned_qty,
        ch12_high=sig.ch12_high,
        ch12_low=sig.ch12_low,
        submit_ms=submit_ms,
    )

    terms = path.terms
    cap_frac = path.config.capacity_fraction
    probe_order = ("low", "high") if path.config.probes == "LOW_THEN_HIGH" else ("high", "low")
    quality = tape.quality
    prov = tape.source_tag

    rem_cap = ZERO
    current_bar_close_px = wait_close
    mark_gap_hit = not bool(tape.mark_valid[bar_idx])
    prev_state: life.State | None = None
    prev_time_ms: int | None = None
    settled_box: list[tuple[Decimal, int, bool]] = []

    def _rec(
        t_ms: int,
        src: str,
        obs: life.Observation,
        *,
        terminal: bool = False,
        allow_decision: bool = False,
    ) -> life.Record:
        return life.Record(
            instrument=path.asset,
            source=src,
            time_ms=t_ms,
            available_ms=t_ms,
            value=obs,
            provenance=prov,
            quality=quality,  # type: ignore[arg-type]
            terminal=terminal,
            allow_decision=allow_decision,
        )

    def _stream():
        nonlocal rem_cap, current_bar_close_px, mark_gap_hit
        current_bar_close_px = wait_close
        m_init = tape.mark_price(bar_idx, "close", allow_perp_proxy=True)
        assert m_init is not None
        yield _rec(
            submit_ms,
            f"dec_wait@{submit_k}",
            life.Observation(mark=m_init, allow_discretionary=False),
            allow_decision=True,
        )
        f_cursor = f_lo
        for k in range(submit_k, last_k + 1):
            open_k = int(tape.time[k])
            close_k = open_k + MS_5M
            is_last = k == last_k
            tradable = bool(tape.volume[k] > 0.0)
            if not tape.mark_valid[k]:
                mark_gap_hit = True
            rem_cap = tape.bar_capacity(k, lot=terms.lot, capacity_fraction=cap_frac)

            m_open = tape.mark_price(k, "open", allow_perp_proxy=True)
            assert m_open is not None
            yield _rec(
                open_k,
                f"open@{k}",
                life.Observation(
                    mark=m_open,
                    trade=to_dec(tape.open[k]) if tradable else None,
                    capacity=rem_cap if tradable else ZERO,
                    allow_discretionary=tradable,
                ),
            )
            on_grid_rate: Decimal | None = None
            while f_cursor < f_hi and int(tape.ft[f_cursor]) <= close_k:
                ft_ms = int(tape.ft[f_cursor])
                f_rate_d = to_dec(tape.f_rate[f_cursor])
                f_cursor += 1
                if ft_ms == close_k:
                    on_grid_rate = f_rate_d
                    break
                m_prev = tape.mark_price(k - 1, "close", allow_perp_proxy=True)
                assert m_prev is not None
                yield _rec(
                    ft_ms,
                    f"fund@{ft_ms}",
                    life.Observation(
                        mark=m_prev,
                        rate=f_rate_d,
                        capacity=rem_cap if tradable else ZERO,
                        sequence="UNKNOWN" if tradable else None,
                        allow_discretionary=False,
                        protective_low=to_dec(tape.low[k]) if tradable else None,
                        protective_high=to_dec(tape.high[k]) if tradable else None,
                    ),
                )
            for field in probe_order:
                m_ext = tape.mark_price(k, field, allow_perp_proxy=True)
                assert m_ext is not None
                p_ext = to_dec(getattr(tape, field)[k]) if tradable else None
                yield _rec(
                    close_k,
                    f"{field}@{k}",
                    life.Observation(
                        mark=m_ext,
                        capacity=rem_cap if tradable else ZERO,
                        allow_discretionary=False,
                        protective_low=p_ext if field == "low" else None,
                        protective_high=p_ext if field == "high" else None,
                    ),
                )
            m_close = tape.mark_price(k, "close", allow_perp_proxy=True)
            assert m_close is not None
            current_bar_close_px = to_dec(tape.close[k])
            if is_last:
                yield _rec(
                    close_k,
                    f"term@{k}",
                    life.Observation(
                        mark=m_close,
                        trade=current_bar_close_px,
                        capacity=rem_cap if tradable else ZERO,
                        rate=on_grid_rate,
                        sequence=path.config.priority if on_grid_rate is not None else None,
                        allow_discretionary=False,
                    ),
                    terminal=True,
                    allow_decision=False,
                )
            else:
                yield _rec(
                    close_k,
                    f"close@{k}",
                    life.Observation(
                        mark=m_close,
                        rate=on_grid_rate,
                        allow_discretionary=False,
                    ),
                    terminal=False,
                    allow_decision=True,
                )

    def _policy(row: life.Record, state: life.State):
        return mgr.decide(row.available_ms, current_bar_close_px, state, path)

    def _on_step(step: life.Step) -> None:
        nonlocal rem_cap, prev_state, prev_time_ms
        for p in step.postings:
            if p.phase in ("OPEN", "EXIT", "PROTECTIVE", "FORCED") and p.delta:
                used = abs(p.delta)
                if used >= rem_cap > ZERO and (step.state.orders or step.state.triggered):
                    mgr.capacity_clipped = True
                rem_cap = max(ZERO, rem_cap - used)
        mgr.book_step(step, prev_state, prev_time_ms)
        prev_state = step.state
        prev_time_ms = step.record.time_ms
        if step.state.insolvent:
            settled_box.append((step.state.cash, step.record.time_ms, False))
            return
        if step.record.terminal:
            unresolved = any(p.phase == "TERMINAL" for p in step.postings) or any(
                o.status == "EXPIRED" for o in step.finished
            )
            settled_box.append((step.state.cash, step.record.time_ms, unresolved or hit_tape_end))
            return
        if mgr.entry_submitted and step.state.quantity == ZERO and not step.state.orders:
            settled_box.append((step.state.cash, step.record.time_ms, False))
            raise _EpisodeSettled

    try:
        life.replay(
            _stream(),
            _policy,
            cash=cash0,
            terms=terms,
            execution=path.execution,
            funding_times=funding_times,
            scenario=path.config.priority,
            on_step=_on_step,
        )
    except _EpisodeSettled:
        pass

    if not settled_box:
        raise ResearchError(f"Rejection wait episode {ep_id} failed to settle")
    final_cash, res_ms, unresolved = settled_box[-1]
    ep = mgr.build_result(
        path=path,
        final_cash=final_cash,
        resolution_ms=res_ms,
        unresolved_tail=unresolved,
        mark_gap_exposed=mark_gap_hit,
        strict_mark_gap_unsupported=False,
    )
    if ep.gross_usdt - ep.fees_usdt - ep.impact_usdt + ep.funding_usdt != ep.net_usdt:
        raise ResearchError(f"Decimal conservation failure on rejection-wait episode {ep_id}")
    return ep


@exact
def evaluate_e_rejection_forked_l2(
    tapes: dict[str, Tape5m],
    prestates: dict[int, ClockPreState],
    p_outcomes: dict[tuple[str, int, int], ForkedOppOutcome],
    rejection_by_key: dict[tuple[str, int, int], bool],
    *,
    adverse: bool,
    spec: PortfolioRiskSpec = TIERS["PORT_MOD_175"],
) -> tuple[dict[tuple[str, int, int], ForkedOppOutcome], dict[str, Any]]:
    """Evaluate E (rejection 5m wait) on forked causal P states; untreated signals retain P verbatim."""
    paths = {a: make_short72_paths(a)[int(adverse)] for a in tapes}
    outcomes: dict[tuple[str, int, int], ForkedOppOutcome] = {}
    stats: dict[str, Any] = {
        "treated_total_raw": 0,
        "treated_non_busy": 0,
        "expired_stop_crossed": 0,
        "expired_channel_reentry": 0,
        "expired_infeasible": 0,
        "expired_capacity": 0,
        "entered_delayed": 0,
        "untreated_retained_p": 0,
        "avoided_traps_n": 0,
        "avoided_traps_p_sum_r": 0.0,
        "missed_winners_n": 0,
        "missed_winners_p_sum_r": 0.0,
        "delayed_entry_p_sum_r": 0.0,
        "delayed_entry_e_sum_r": 0.0,
        "delayed_entry_slip_bps_list": [],
    }

    for t in sorted(prestates):
        st = prestates[t]
        nav = st.pre_nav
        base_unit = nav * _MOD_UNIT

        # Untreated signals keep exact P outcome; treated non-busy signals evaluate 1-bar wait
        treated_survivors: dict[
            str, tuple[L3Signal, V15AssetPath, Decimal, Decimal, Decimal, Request, Decimal]
        ] = {}

        for a, sig in sorted(st.batch_signals.items()):
            key = (a, t, int(sig.side))
            is_rej = bool(rejection_by_key[key])
            if not is_rej:
                outcomes[key] = p_outcomes[key]
                stats["untreated_retained_p"] += 1
                continue

            stats["treated_total_raw"] += 1
            target = _MOD_UNIT if st.same_side_by_asset[a] >= 2 else (_MOD_UNIT * _HALF)
            if a in st.busy_assets:
                outcomes[key] = p_outcomes[key]
                continue

            stats["treated_non_busy"] += 1
            tape = tapes[a]
            path = paths[a]
            # Freeze initial stop from t_0 exactly as P does
            p_ticket, _p_reason = prepare(tape, sig, path, nav, target, "A")
            if p_ticket is None:
                outcomes[key] = p_outcomes[key]
                continue
            frozen_stop = p_ticket.stop

            k_wait = int(sig.bar_idx)
            w_low = to_dec(tape.low[k_wait])
            w_high = to_dec(tape.high[k_wait])
            w_close = to_dec(tape.close[k_wait])
            w_mark = tape.mark_price(k_wait, "close", allow_perp_proxy=False)

            # 1) Check if original stop crossed during wait bar
            stop_crossed = (w_low <= frozen_stop) if sig.side == 1 else (w_high >= frozen_stop)
            if stop_crossed:
                stats["expired_stop_crossed"] += 1
                outcomes[key] = _zero_opp_outcome(
                    symbol=a,
                    origin_ms=t,
                    side=sig.side,
                    status="EXPIRED_STOP_CROSSED",
                    reasons=("E_WAIT_STOP_CROSSED",),
                    pre_nav=nav,
                    requested_risk=target,
                )
                continue

            # 2) Check if completed 5m wait bar close is still strictly beyond frozen prior-12 channel
            prior12_h, prior12_l = frozen_breakout_channel_12(tape, int(sig.bar_idx), int(sig.side))
            still_beyond = (w_close > prior12_h) if sig.side == 1 else (w_close < prior12_l)
            if not still_beyond:
                stats["expired_channel_reentry"] += 1
                outcomes[key] = _zero_opp_outcome(
                    symbol=a,
                    origin_ms=t,
                    side=sig.side,
                    status="EXPIRED_CHANNEL_REENTRY",
                    reasons=("E_WAIT_CHANNEL_REENTRY",),
                    pre_nav=nav,
                    requested_risk=target,
                )
                continue

            # 3) Resize at actionable wait-bar close quote & recheck feasibility
            quote_wait, _ = path.execution.quote(w_close, sig.side)
            if (
                w_mark is None
                or w_mark <= ZERO
                or (w_mark - frozen_stop) * sig.side <= ZERO
                or (quote_wait - frozen_stop) * sig.side <= ZERO
            ):
                stats["expired_infeasible"] += 1
                outcomes[key] = _zero_opp_outcome(
                    symbol=a,
                    origin_ms=t,
                    side=sig.side,
                    status="EXPIRED_INFEASIBLE",
                    reasons=("E_WAIT_INFEASIBLE",),
                    pre_nav=nav,
                    requested_risk=target,
                )
                continue

            unit_wait = abs(quote_wait - frozen_stop)
            eff = path.filters.resolve(t + MS_5M)
            req = Request(
                sig.side,
                target,
                w_mark / unit_wait,
                "A",
                eff.lot_step * unit_wait / nav,
                max(eff.min_qty, eff.min_notional / w_close) * unit_wait / nav,
            )
            treated_survivors[a] = (sig, path, frozen_stop, unit_wait, w_mark, req, target)

        if not treated_survivors:
            continue

        # Recompute portfolio exposure including untreated signals admitted at clock t before granting wait orders
        untreated_admit_gross_a = ZERO
        untreated_admit_gross = ZERO
        untreated_admit_signed = ZERO
        untreated_admit_lev = ZERO
        for a, sig in sorted(st.batch_signals.items()):
            key = (a, t, int(sig.side))
            if not rejection_by_key[key]:
                po = p_outcomes[key]
                if po.filled:
                    ar = D(str(po.allocated_risk))
                    # Reconstruct leverage_per_risk from ticket at t_0
                    tk_u, _ = prepare(tapes[a], sig, paths[a], nav, D(str(po.requested_risk)), "A")
                    if tk_u is not None:
                        untreated_admit_gross_a += ar
                        untreated_admit_gross += ar
                        untreated_admit_signed += sig.side * ar
                        untreated_admit_lev += tk_u.request.leverage_per_risk * ar
        held_after_t0 = Exposure(
            st.held.gross_a + untreated_admit_gross_a,
            st.held.gross + untreated_admit_gross,
            st.held.signed + untreated_admit_signed,
            st.held.leverage + untreated_admit_lev,
        )
        grants = allocate_batch(
            spec, held_after_t0, {a: tup[5] for a, tup in treated_survivors.items()}
        )

        for a, (
            sig,
            path,
            frozen_stop,
            unit_wait,
            w_mark,
            req,
            target,
        ) in treated_survivors.items():
            key = (a, t, int(sig.side))
            grant = grants[a]
            reasons = list(grant.reasons)
            if not grant.risk:
                stats["expired_infeasible"] += 1
                outcomes[key] = _zero_opp_outcome(
                    symbol=a,
                    origin_ms=t,
                    side=sig.side,
                    status="EXPIRED_INFEASIBLE",
                    reasons=tuple(reasons or ["E_WAIT_GRANT_ZERO"]),
                    pre_nav=nav,
                    requested_risk=target,
                )
                continue

            eff = path.filters.resolve(t + MS_5M)
            qty = (grant.risk / req.step).to_integral_value() * eff.lot_step
            # Recheck lifecycle margin feasibility at wait mark
            m_px, m_fee = path.execution.quote(w_mark, sig.side)
            req_per_coin = w_mark * path.terms.initial + abs(m_px - w_mark) + m_fee
            if qty <= ZERO or qty * req_per_coin > nav:
                stats["expired_infeasible"] += 1
                outcomes[key] = _zero_opp_outcome(
                    symbol=a,
                    origin_ms=t,
                    side=sig.side,
                    status="EXPIRED_INFEASIBLE",
                    reasons=("E_WAIT_MARGIN",),
                    pre_nav=nav,
                    requested_risk=target,
                )
                continue

            tape = tapes[a]
            # First eligible open after submit at t+5m (+1s activation) is bar_idx + 2
            cap = tape.bar_capacity(
                sig.bar_idx + 2, lot=path.terms.lot, capacity_fraction=path.config.capacity_fraction
            )
            if not cap:
                cap = tape.bar_capacity(
                    sig.bar_idx + 3,
                    lot=path.terms.lot,
                    capacity_fraction=path.config.capacity_fraction,
                )
            if cap * unit_wait < FLOOR * target * nav:
                stats["expired_capacity"] += 1
                outcomes[key] = _zero_opp_outcome(
                    symbol=a,
                    origin_ms=t,
                    side=sig.side,
                    status="EXPIRED_CAPACITY",
                    reasons=("E_WAIT_CAPACITY",),
                    pre_nav=nav,
                    requested_risk=target,
                )
                continue

            ep = run_episode_rejection_wait_lifecycle(
                tape,
                sig=sig,
                path=path,
                cash0=nav,
                frozen_stop=frozen_stop,
                planned_qty=qty,
                budget=nav * target,
            )
            if (
                ep.unresolved_tail
                or ep.resolution_ms >= DEV_CUTOFF_MS
                or ep.resolution_ms - t > PURGE_72H_MS
                or ep.exit_reason == "FORCED"
            ):
                raise ResearchError(f"Unsafe E execution tail {a} {t}")
            if ep.filled_qty < qty:
                reasons.append("CAPACITY")
            status = "BLOCKED"
            if ep.filled:
                status = "CLIPPED" if reasons else "ADMITTED"
                stats["entered_delayed"] += 1
            else:
                stats["expired_capacity"] += 1

            committed = unit_wait * ep.filled_qty
            net_r_mod = float(ep.net_usdt / base_unit) if base_unit > ZERO else 0.0
            net_r_trade = float(ep.net_usdt / committed) if committed > ZERO else 0.0
            outcomes[key] = ForkedOppOutcome(
                symbol=a,
                origin_ms=t,
                side=sig.side,
                filled=bool(ep.filled),
                status=status,
                reasons=tuple(dict.fromkeys(reasons)),
                pre_nav=float(nav),
                base_mod_unit_usdt=float(base_unit),
                requested_risk=float(target),
                allocated_risk=float(grant.risk),
                committed_risk_usdt=float(committed),
                net_usdt=float(ep.net_usdt),
                gross_usdt=float(ep.gross_usdt),
                fees_usdt=float(ep.fees_usdt),
                impact_usdt=float(ep.impact_usdt),
                funding_usdt=float(ep.funding_usdt),
                turnover_usdt=float(ep.turnover_usdt),
                holding_ms=int(ep.holding_ms),
                margin_ms=float(ep.margin_ms),
                net_r_mod=net_r_mod,
                net_r_trade=net_r_trade,
                exit_reason=str(ep.exit_reason),
                entry_ref_px=float(ep.entry_vwap) if ep.entry_vwap is not None else None,
                first_fill_ms=int(ep.first_fill_ms) if ep.first_fill_ms is not None else None,
                resolution_ms=int(ep.resolution_ms),
            )

    # Attribute avoided traps vs missed winners vs delayed entry execution on treated non-busy P fills
    for key, is_rej in rejection_by_key.items():
        if not is_rej:
            continue
        po = p_outcomes[key]
        eo = outcomes[key]
        if not po.filled:
            continue
        if not eo.filled:
            if po.net_r_mod <= 0.0:
                stats["avoided_traps_n"] += 1
                stats["avoided_traps_p_sum_r"] += po.net_r_mod
            else:
                stats["missed_winners_n"] += 1
                stats["missed_winners_p_sum_r"] += po.net_r_mod
        else:
            stats["delayed_entry_p_sum_r"] += po.net_r_mod
            stats["delayed_entry_e_sum_r"] += eo.net_r_mod
            if po.entry_ref_px and eo.entry_ref_px and po.entry_ref_px > 0:
                # Positive = adverse entry price move (paid worse price by waiting 5m)
                slip_bps = key[2] * (eo.entry_ref_px - po.entry_ref_px) / po.entry_ref_px * 10000.0
                stats["delayed_entry_slip_bps_list"].append(float(slip_bps))

    slips = stats.pop("delayed_entry_slip_bps_list")
    stats["avoided_traps_net_gain_r"] = -stats["avoided_traps_p_sum_r"]
    stats["missed_winners_net_loss_r"] = -stats["missed_winners_p_sum_r"]
    stats["net_expiration_value_r"] = (
        stats["avoided_traps_net_gain_r"] + stats["missed_winners_net_loss_r"]
    )
    stats["delayed_entry_delta_r"] = stats["delayed_entry_e_sum_r"] - stats["delayed_entry_p_sum_r"]
    stats["delayed_entry_mean_adverse_slip_bps"] = float(np.mean(slips)) if slips else None
    stats["delayed_entry_median_adverse_slip_bps"] = float(np.median(slips)) if slips else None
    return outcomes, stats


# ---------------------------------------------------------------------------
# 7. OV4 Target Builder, Matched-Risk Controls, Summarizer & Full B1 Driver
# ---------------------------------------------------------------------------


def _build_ov4_targets(
    feat_df: pd.DataFrame,
    hi_mask: np.ndarray,
    *,
    active_start_ms: int = FOLD_2024_START_MS,
) -> dict[tuple[str, int, int], Decimal]:
    """OV4 multipliers on MOD 0.0175 (1.25 / 1.00 / 0.50), clipped at 0.025; P fallback < active_start_ms."""
    targets: dict[tuple[str, int, int], Decimal] = {}
    oms = feat_df["origin_ms"].to_numpy(dtype=np.int64)
    syms = feat_df["symbol"].astype(str).to_numpy()
    sides = feat_df["side"].to_numpy(dtype=int)
    syncs = feat_df["same_side_batch"].to_numpy(dtype=int)
    for i in range(len(feat_df)):
        if syncs[i] == 1:
            t_req = _MOD_UNIT * _HALF
        elif oms[i] >= active_start_ms and bool(hi_mask[i]):
            t_req = min(_MAX_INDIV_REQ, _MOD_UNIT * _OV4_HI)
        else:
            t_req = _MOD_UNIT
        targets[(str(syms[i]), int(oms[i]), int(sides[i]))] = t_req
    return targets


def _build_p_targets(feat_df: pd.DataFrame) -> dict[tuple[str, int, int], Decimal]:
    targets: dict[tuple[str, int, int], Decimal] = {}
    for r in feat_df.itertuples(index=False):
        t_req = _MOD_UNIT if int(r.same_side_batch) >= 2 else (_MOD_UNIT * _HALF)
        targets[(str(r.symbol), int(r.origin_ms), int(r.side))] = t_req
    return targets


def _build_matched_risk_targets(
    prestates: dict[int, ClockPreState],
    arm_targets: dict[tuple[str, int, int], Decimal],
) -> dict[tuple[str, int, int], Decimal]:
    """Redistribute arm's total requested budget uniformly within each eligible synchronized batch."""
    ctrl: dict[tuple[str, int, int], Decimal] = dict(arm_targets)
    for t, st in prestates.items():
        elig_sync_keys = [
            (a, t, int(sig.side))
            for a, sig in sorted(st.batch_signals.items())
            if a not in st.busy_assets and st.same_side_by_asset[a] >= 2
        ]
        if len(elig_sync_keys) >= 2:
            total_req = sum((arm_targets[k] for k in elig_sync_keys), ZERO)
            uni = min(_MAX_INDIV_REQ, total_req / Decimal(len(elig_sync_keys)))
            for k in elig_sync_keys:
                ctrl[k] = uni
    return ctrl


def _build_const_sync_uplift_targets(
    feat_df: pd.DataFrame,
    const_sync_mult: np.ndarray,
    *,
    active_start_ms: int = FOLD_2024_START_MS,
) -> dict[tuple[str, int, int], Decimal]:
    """Apply prior training mean sync uplift uniformly to all sync>=2 opportunities in test fold."""
    targets: dict[tuple[str, int, int], Decimal] = {}
    oms = feat_df["origin_ms"].to_numpy(dtype=np.int64)
    syms = feat_df["symbol"].astype(str).to_numpy()
    sides = feat_df["side"].to_numpy(dtype=int)
    syncs = feat_df["same_side_batch"].to_numpy(dtype=int)
    for i in range(len(feat_df)):
        if syncs[i] == 1:
            t_req = _MOD_UNIT * _HALF
        elif oms[i] >= active_start_ms:
            mult_d = D(f"{float(const_sync_mult[i]):.10f}")
            t_req = min(_MAX_INDIV_REQ, _MOD_UNIT * mult_d)
        else:
            t_req = _MOD_UNIT
        targets[(str(syms[i]), int(oms[i]), int(sides[i]))] = t_req
    return targets


def _summarize_l2_outcomes(
    keys: list[tuple[str, int, int]],
    outcomes: dict[tuple[str, int, int], ForkedOppOutcome],
) -> dict[str, Any]:
    """Summarize L2 metrics: per-opp, per-fill, per-capital-hour, fees/funding/rejects/nonfills."""
    ops = [outcomes[k] for k in keys]
    n_opp = len(ops)
    fills = [o for o in ops if o.filled]
    n_fill = len(fills)
    sum_net_r_mod = float(sum(o.net_r_mod for o in ops))
    sum_net_usdt = float(sum(o.net_usdt for o in ops))
    sum_gross_usdt = float(sum(o.gross_usdt for o in ops))
    sum_fees_usdt = float(sum(o.fees_usdt for o in ops))
    sum_impact_usdt = float(sum(o.impact_usdt for o in ops))
    sum_funding_usdt = float(sum(o.funding_usdt for o in ops))
    sum_turnover_usdt = float(sum(o.turnover_usdt for o in ops))
    sum_committed_mod_units = float(
        sum(o.committed_risk_usdt / o.base_mod_unit_usdt for o in fills if o.base_mod_unit_usdt > 0)
    )
    sum_risk_hours = float(
        sum(
            (o.committed_risk_usdt / o.base_mod_unit_usdt) * (o.holding_ms / float(MS_1H))
            for o in fills
            if o.base_mod_unit_usdt > 0
        )
    )
    sum_margin_hours = float(sum(o.margin_ms / float(MS_1H) for o in fills))
    sum_fees_r = float(
        sum(o.fees_usdt / o.base_mod_unit_usdt for o in fills if o.base_mod_unit_usdt > 0)
    )
    sum_impact_r = float(
        sum(o.impact_usdt / o.base_mod_unit_usdt for o in fills if o.base_mod_unit_usdt > 0)
    )
    sum_funding_r = float(
        sum(o.funding_usdt / o.base_mod_unit_usdt for o in fills if o.base_mod_unit_usdt > 0)
    )

    same_symbol_blocked = sum(1 for o in ops if "SAME_SYMBOL" in o.reasons)
    clipped_count = sum(1 for o in ops if o.status == "CLIPPED")
    expired_count = sum(1 for o in ops if o.status.startswith("EXPIRED"))
    nonfill_other = n_opp - n_fill - same_symbol_blocked - expired_count

    return {
        "n_opportunities": n_opp,
        "n_fills": n_fill,
        "fill_rate": float(n_fill / n_opp) if n_opp else 0.0,
        "same_symbol_blocked": same_symbol_blocked,
        "clipped_fills": clipped_count,
        "expired_count": expired_count,
        "other_rejects_or_nonfills": nonfill_other,
        "sum_net_r_mod": sum_net_r_mod,
        "mean_net_r_per_opp": sum_net_r_mod / n_opp if n_opp else 0.0,
        "mean_net_r_per_fill_mod": sum_net_r_mod / n_fill if n_fill else None,
        "mean_trade_r_equal_weight": (
            float(np.mean([o.net_r_trade for o in fills])) if fills else None
        ),
        "exposure_normalized_mean_r": (
            sum_net_r_mod / sum_committed_mod_units if sum_committed_mod_units > 0 else None
        ),
        "sum_committed_mod_units": sum_committed_mod_units,
        "mean_committed_mod_units_per_opp": sum_committed_mod_units / n_opp if n_opp else 0.0,
        "net_r_per_risk_unit_hour": sum_net_r_mod / sum_risk_hours if sum_risk_hours > 0 else None,
        "net_usdt_per_margin_hour": sum_net_usdt / sum_margin_hours
        if sum_margin_hours > 0
        else None,
        "total_risk_unit_hours": sum_risk_hours,
        "sum_fees_r_mod": sum_fees_r,
        "sum_impact_r_mod": sum_impact_r,
        "sum_funding_r_mod": sum_funding_r,
        "sum_gross_usdt": sum_gross_usdt,
        "sum_fees_usdt": sum_fees_usdt,
        "sum_impact_usdt": sum_impact_usdt,
        "sum_funding_usdt": sum_funding_usdt,
        "sum_net_usdt": sum_net_usdt,
        "sum_turnover_usdt": sum_turnover_usdt,
        "win_rate_fills": float(np.mean([o.net_usdt > 0 for o in fills])) if fills else None,
    }


def _conditional_b1_breakdowns(
    df_fwd: pd.DataFrame,
    arm_cols: tuple[str, ...],
) -> dict[str, Any]:
    """Conditional breakdowns of D vs R vs F vs P by sync count, asset, and volatility rank tertiles."""
    out: dict[str, Any] = {"by_sync": {}, "by_asset": {}, "by_vol_rank_tertile": {}}
    ranks = df_fwd["prior_atr_rank"].to_numpy(dtype=float)
    q33, q67 = float(np.nanquantile(ranks, 1.0 / 3.0)), float(np.nanquantile(ranks, 2.0 / 3.0))

    def _slice_stats(sub: pd.DataFrame) -> dict[str, Any]:
        res: dict[str, Any] = {"n": len(sub)}
        for col in arm_cols:
            vals = sub[col].to_numpy(dtype=float)
            res[col] = {
                "sum_r": float(vals.sum()),
                "mean_r": float(vals.mean()) if len(vals) else None,
                "delta_vs_P_mean_r": (
                    float((vals - sub["P"].to_numpy(dtype=float)).mean()) if len(vals) else None
                ),
            }
        return res

    for s_lbl, mask in (
        ("sync_1", df_fwd["same_side_batch"] == 1),
        ("sync_2", df_fwd["same_side_batch"] == 2),
        ("sync_3", df_fwd["same_side_batch"] == 3),
        ("sync_ge2", df_fwd["same_side_batch"] >= 2),
    ):
        out["by_sync"][s_lbl] = _slice_stats(df_fwd[mask])

    for a in ASSETS:
        out["by_asset"][a] = _slice_stats(df_fwd[df_fwd["symbol"] == a])

    for v_lbl, mask in (
        ("low_vol_rank", ranks <= q33),
        ("mid_vol_rank", (ranks > q33) & (ranks <= q67)),
        ("high_vol_rank", ranks > q67),
    ):
        out["by_vol_rank_tertile"][v_lbl] = _slice_stats(df_fwd[mask])
    out["vol_rank_tertile_cutpoints"] = {"q33": q33, "q67": q67}
    return out


@dataclass(frozen=True)
class B1Result:
    """Complete B1 outputs including causal D-HI map handed off to B2."""

    feat_df: pd.DataFrame
    d_forward_hi_by_key: dict[tuple[str, int, int], bool]
    d_frozen_hi_by_key: dict[tuple[str, int, int], bool]
    p_outcomes_by_cost: dict[str, dict[tuple[str, int, int], ForkedOppOutcome]]
    report: dict[str, Any]


def run_b1_signal_study(
    b0: B0Bundle,
    tapes: dict[str, Tape5m],
    baseline: dict[str, list[L3Signal]],
    ledger: TrialLedger,
    *,
    pilot_dir: Path = PILOT_DIR,
    wave1_dir: Path = WAVE1_DIR,
    mech_dir: Path = BASE_MECH_DIR,
    f4_dir: Path = BASE_F4_DIR,
) -> B1Result:
    """Run complete Checkpoint 2 (B1): feature audit, L1 fits, forked L2 arms & controls, MBB stats."""
    if not b0.report.get("gate_passed"):
        raise ResearchError("B1 refused to start: B0 alignment gate did not pass")

    # Freeze B1 contract before reading/evaluating any new DEV economic outcomes
    ledger.log(
        event="stage_contract_frozen",
        stage="B1",
        family_id=None,
        variant_id="B1_MANIFEST_CONTRACT",
        charge_if_new_family=False,
        verdict="FROZEN",
        details=B1_MANIFEST_CONTRACT,
    )

    p_var = VARIANT_BY_NAME["PORT_MOD_175+BATCH+SOL_SUB"]
    p_sigs = variant_signals_v21(p_var, baseline)

    # 1. Build strictly causal feature table & audits
    feat_df, feat_audit = build_b1_feature_table(
        b0.mapping_df,
        tapes,
        baseline,
        mech_dir=mech_dir,
        f4_dir=f4_dir,
        pilot_dir=pilot_dir,
    )
    all_keys = [
        (str(r.symbol), int(r.origin_ms), int(r.side)) for r in feat_df.itertuples(index=False)
    ]
    oms_all = feat_df["origin_ms"].to_numpy(dtype=np.int64)
    fwd_mask = oms_all >= FOLD_2024_START_MS
    fwd_keys = [k for k, m in zip(all_keys, fwd_mask, strict=True) if m]

    # 2. Extract exact causal pre-action states from P for BASE & ADV
    prestates_by_cost = {
        cost: extract_p_clock_prestates(tapes, p_sigs, b0.p_runs[cost]) for cost in COSTS
    }

    # 3. Verify forked L2 P reproduces chronological P bit-for-bit on every opportunity!
    p_targets = _build_p_targets(feat_df)
    p_outcomes_by_cost: dict[str, dict[tuple[str, int, int], ForkedOppOutcome]] = {}
    p_base_out, p_base_ceil = evaluate_sizing_arm_forked_l2(
        tapes, prestates_by_cost[BASE], p_targets, adverse=False
    )
    p_adv_out, _ = evaluate_sizing_arm_forked_l2(
        tapes, prestates_by_cost[ADV], p_targets, adverse=True, pinned_ceilings=p_base_ceil
    )
    p_outcomes_by_cost[BASE] = p_base_out
    p_outcomes_by_cost[ADV] = p_adv_out

    for cost in COSTS:
        ref_map = {
            (tr.episode.asset, int(tr.episode.decision_ms), int(tr.episode.side)): tr
            for tr in b0.p_runs[cost].trades
            if tr.episode.filled
        }
        for key in all_keys:
            out_k = p_outcomes_by_cost[cost][key]
            ref_tr = ref_map.get(key)
            if (ref_tr is not None) != out_k.filled:
                raise ResearchError(f"Forked P fill parity mismatch on {cost} {key}")
            if ref_tr is not None and abs(float(ref_tr.episode.net_usdt) - out_k.net_usdt) > 1e-9:
                raise ResearchError(f"Forked P net_usdt parity mismatch on {cost} {key}")

    # 4. Fit L1 models (strictly BEFORE L2 economic evaluation)
    _d_frozen_scores, d_frozen_hi, d_frozen_reconcile = evaluate_d_frozen_reconciliation(
        feat_df, pilot_dir=pilot_dir, wave1_dir=wave1_dir
    )
    d_fwd = fit_d_forward(feat_df, pilot_dir=pilot_dir)
    r_fwd = fit_r_forward(feat_df)
    f_fwd = fit_f_forward_and_ablations(feat_df)
    h_gate = evaluate_h_conditional_gate(feat_df, d_fwd["hi_q89"], f_fwd["hi_q89"])

    # 5. Evaluate paired L2 forked outcomes for all B1 arms & controls across BASE and ADV
    def _run_paired_sizing(
        targets: dict[tuple[str, int, int], Decimal],
    ) -> dict[str, dict[tuple[str, int, int], ForkedOppOutcome]]:
        out_b, ceil_b = evaluate_sizing_arm_forked_l2(
            tapes, prestates_by_cost[BASE], targets, adverse=False
        )
        out_a, _ = evaluate_sizing_arm_forked_l2(
            tapes, prestates_by_cost[ADV], targets, adverse=True, pinned_ceilings=ceil_b
        )
        return {BASE: out_b, ADV: out_a}

    arm_outcomes: dict[str, dict[str, dict[tuple[str, int, int], ForkedOppOutcome]]] = {
        "P": p_outcomes_by_cost
    }

    # Primary selectable sizing arms (D, R, F, plus H only if activated) + controls
    sizing_specs: list[tuple[str, np.ndarray, np.ndarray | None, int]] = [
        ("D", d_fwd["hi_q89"], d_fwd["const_sync_mult"], FOLD_2024_START_MS),
        ("R", r_fwd["hi_q89"], r_fwd["const_sync_mult"], FOLD_2024_START_MS),
        ("F", f_fwd["hi_q89"], f_fwd["const_sync_mult"], FOLD_2024_START_MS),
    ]
    if h_gate["any_fold_activated"]:
        sizing_specs.append(("H", h_gate["hi_mask"], h_gate["const_sync_mult"], FOLD_2024_START_MS))

    for arm_name, hi_arr, const_mult, act_start in sizing_specs:
        arm_t = _build_ov4_targets(feat_df, hi_arr, active_start_ms=act_start)
        arm_outcomes[arm_name] = _run_paired_sizing(arm_t)
        # Matched-risk allocation control (uniform redistribution within eligible sync batches)
        mr_t_base = _build_matched_risk_targets(prestates_by_cost[BASE], arm_t)
        mr_t_adv = _build_matched_risk_targets(prestates_by_cost[ADV], arm_t)
        mr_b, mr_ceil = evaluate_sizing_arm_forked_l2(
            tapes, prestates_by_cost[BASE], mr_t_base, adverse=False
        )
        mr_a, _ = evaluate_sizing_arm_forked_l2(
            tapes, prestates_by_cost[ADV], mr_t_adv, adverse=True, pinned_ceilings=mr_ceil
        )
        arm_outcomes[f"CTRL_MATCHED_RISK_{arm_name}"] = {BASE: mr_b, ADV: mr_a}
        # Constant sync uplift control (prior training mean sync uplift)
        assert const_mult is not None
        cs_t = _build_const_sync_uplift_targets(feat_df, const_mult, active_start_ms=act_start)
        arm_outcomes[f"CTRL_CONST_SYNC_{arm_name}"] = _run_paired_sizing(cs_t)

    # Diagnostic-only arms (+0 trials): D_frozen transfer to P, D q85/q90 warm-up sensitivity, F_sync_only
    arm_outcomes["D_FROZEN_DIAG"] = _run_paired_sizing(
        _build_ov4_targets(feat_df, d_frozen_hi, active_start_ms=FOLD_2023_START_MS)
    )
    arm_outcomes["D_Q85_DIAG"] = _run_paired_sizing(
        _build_ov4_targets(feat_df, d_fwd["hi_q85"], active_start_ms=FOLD_2024_START_MS)
    )
    arm_outcomes["D_Q90_DIAG"] = _run_paired_sizing(
        _build_ov4_targets(feat_df, d_fwd["hi_q90"], active_start_ms=FOLD_2024_START_MS)
    )
    arm_outcomes["F_SYNC_ONLY_CTRL"] = _run_paired_sizing(
        _build_ov4_targets(
            feat_df, f_fwd["sync_only_control"]["hi_q89"], active_start_ms=FOLD_2024_START_MS
        )
    )

    # Arm E: Rejection entry timing (full 2023-2026 support!)
    rej_by_key = {
        (str(r.symbol), int(r.origin_ms), int(r.side)): bool(r.is_rejection_bar)
        for r in feat_df.itertuples(index=False)
    }
    e_base, e_stats_base = evaluate_e_rejection_forked_l2(
        tapes, prestates_by_cost[BASE], p_outcomes_by_cost[BASE], rej_by_key, adverse=False
    )
    e_adv, e_stats_adv = evaluate_e_rejection_forked_l2(
        tapes, prestates_by_cost[ADV], p_outcomes_by_cost[ADV], rej_by_key, adverse=True
    )
    arm_outcomes["E"] = {BASE: e_base, ADV: e_adv}

    # 6. Assemble paired per-opportunity DataFrames for BOTH forward window (2024-2026) and whole calendar (2023-2026)
    def _build_r_df(cost: str) -> pd.DataFrame:
        cols: dict[str, Any] = {
            "symbol": feat_df["symbol"].to_numpy(),
            "origin_ms": feat_df["origin_ms"].to_numpy(dtype=np.int64),
            "side": feat_df["side"].to_numpy(dtype=int),
            "period": feat_df["period"].to_numpy(),
            "same_side_batch": feat_df["same_side_batch"].to_numpy(dtype=int),
            "prior_atr_rank": feat_df["prior_atr_rank"].to_numpy(dtype=float),
        }
        for aname, by_c in arm_outcomes.items():
            cmap = by_c[cost]
            cols[aname] = np.array([cmap[k].net_r_mod for k in all_keys], dtype=np.float64)
            # Also exposure-matched (risk-budget normalized) R relative to P's mean committed risk on the window
            cols[f"{aname}__comm"] = np.array(
                [
                    cmap[k].committed_risk_usdt / cmap[k].base_mod_unit_usdt
                    if cmap[k].base_mod_unit_usdt > 0
                    else 0.0
                    for k in all_keys
                ],
                dtype=np.float64,
            )
        return pd.DataFrame(cols)

    df_adv_all = _build_r_df(ADV)
    df_base_all = _build_r_df(BASE)
    df_adv_fwd = df_adv_all[df_adv_all["origin_ms"] >= FOLD_2024_START_MS].reset_index(drop=True)
    df_base_fwd = df_base_all[df_base_all["origin_ms"] >= FOLD_2024_START_MS].reset_index(drop=True)

    # 7. Simultaneous moving-block bootstrap (14d & 28d, B=2000, seed=20261218) across selectable B1 contrasts
    primary_arms = ["D", "R", "F", "E"] + (["H"] if h_gate["any_fold_activated"] else [])

    def _exposure_matched_delta(df_w: pd.DataFrame, arm: str, ctrl: str) -> np.ndarray:
        c_arm = float(df_w[f"{arm}__comm"].sum())
        c_ctrl = float(df_w[f"{ctrl}__comm"].sum())
        scale = (c_ctrl / c_arm) if c_arm > 1e-12 else 1.0
        return df_w[arm].to_numpy(dtype=float) * scale - df_w[ctrl].to_numpy(dtype=float)

    fwd_deltas_adv: dict[str, np.ndarray] = {}
    fwd_selectable: list[str] = []
    for arm in primary_arms:
        cname_p = f"{arm}_vs_P"
        fwd_deltas_adv[cname_p] = df_adv_fwd[arm].to_numpy(float) - df_adv_fwd["P"].to_numpy(float)
        fwd_selectable.append(cname_p)
        fwd_deltas_adv[f"{arm}_vs_P_exposure_matched"] = _exposure_matched_delta(
            df_adv_fwd, arm, "P"
        )
        if arm in ("D", "R", "F", "H"):
            cname_mr = f"{arm}_vs_CTRL_MATCHED_RISK"
            cname_cs = f"{arm}_vs_CTRL_CONST_SYNC"
            fwd_deltas_adv[cname_mr] = df_adv_fwd[arm].to_numpy(float) - df_adv_fwd[
                f"CTRL_MATCHED_RISK_{arm}"
            ].to_numpy(float)
            fwd_deltas_adv[cname_cs] = df_adv_fwd[arm].to_numpy(float) - df_adv_fwd[
                f"CTRL_CONST_SYNC_{arm}"
            ].to_numpy(float)
            fwd_selectable.extend([cname_mr, cname_cs])

    mbb_fwd_adv = evaluate_simultaneous_mbb(
        fwd_deltas_adv,
        df_adv_fwd["origin_ms"].to_numpy(np.int64),
        cal_start_ms=FOLD_2024_START_MS,
        cal_end_excl_ms=CAL_END_EXCL_MS,
        block_lengths=MBB_BLOCK_LENGTHS,
        n_resamples=MBB_RESAMPLES,
        seed=MBB_SEED,
        selectable_names=tuple(fwd_selectable),
    )

    # Full-calendar MBB (2023-2026) — especially required for E (full 4-period support) & whole-calendar view
    all_deltas_adv: dict[str, np.ndarray] = {
        f"{arm}_vs_P": df_adv_all[arm].to_numpy(float) - df_adv_all["P"].to_numpy(float)
        for arm in primary_arms
    }
    all_deltas_adv["E_vs_P_exposure_matched"] = _exposure_matched_delta(df_adv_all, "E", "P")
    all_deltas_adv["D_FROZEN_DIAG_vs_P"] = df_adv_all["D_FROZEN_DIAG"].to_numpy(float) - df_adv_all[
        "P"
    ].to_numpy(float)
    mbb_all_adv = evaluate_simultaneous_mbb(
        all_deltas_adv,
        df_adv_all["origin_ms"].to_numpy(np.int64),
        cal_start_ms=FOLD_2023_START_MS,
        cal_end_excl_ms=CAL_END_EXCL_MS,
        block_lengths=MBB_BLOCK_LENGTHS,
        n_resamples=MBB_RESAMPLES,
        seed=MBB_SEED,
        selectable_names=tuple(f"{arm}_vs_P" for arm in primary_arms),
    )

    # 8. Build per-arm L2 reports, selection gates & charge trials in exploration_log.jsonl
    arm_reports: dict[str, Any] = {}
    b1_shortlist: list[str] = []

    for arm in primary_arms:
        is_full_support = arm == "E"
        eval_adv = df_adv_all if is_full_support else df_adv_fwd
        eval_base = df_base_all if is_full_support else df_base_fwd
        eval_periods = ALL_PERIODS if is_full_support else FORWARD_PERIODS
        eval_mbb = mbb_all_adv if is_full_support else mbb_fwd_adv

        vs_p_adv = paired_slice_breakdowns(eval_adv, arm, "P", periods=eval_periods)
        vs_p_base = paired_slice_breakdowns(eval_base, arm, "P", periods=eval_periods)
        vs_p_fwd_adv = paired_slice_breakdowns(df_adv_fwd, arm, "P", periods=FORWARD_PERIODS)

        vs_mr_adv = (
            paired_slice_breakdowns(
                df_adv_fwd, arm, f"CTRL_MATCHED_RISK_{arm}", periods=FORWARD_PERIODS
            )
            if arm in ("D", "R", "F", "H")
            else None
        )
        vs_cs_adv = (
            paired_slice_breakdowns(
                df_adv_fwd, arm, f"CTRL_CONST_SYNC_{arm}", periods=FORWARD_PERIODS
            )
            if arm in ("D", "R", "F", "H")
            else None
        )

        # Exposure-matched delta on primary window
        em_delta_adv = _exposure_matched_delta(eval_adv, arm, "P")
        em_delta_base = _exposure_matched_delta(eval_base, arm, "P")
        em_mean_adv = float(np.mean(em_delta_adv))
        em_mean_base = float(np.mean(em_delta_base))

        raw_delta_adv = float(vs_p_adv["overall"]["delta_mean_r"] or 0.0)
        raw_delta_base = float(vs_p_base["overall"]["delta_mean_r"] or 0.0)
        tail_ok = bool(vs_p_adv["top_decile_retention"]["passes_85pct"])
        min_yrs = 3 if is_full_support else 2
        yrs_ok = int(vs_p_adv["periods_improved"]) >= min_yrs
        base_agrees = raw_delta_adv > 0.0 and raw_delta_base > 0.0

        ctrl_mr_pos = True
        ctrl_cs_pos = True
        if arm in ("D", "R", "F", "H"):
            assert vs_mr_adv is not None and vs_cs_adv is not None
            ctrl_mr_pos = float(vs_mr_adv["overall"]["delta_mean_r"] or 0.0) > 0.0
            ctrl_cs_pos = float(vs_cs_adv["overall"]["delta_mean_r"] or 0.0) > 0.0

        c14 = eval_mbb["14d"]["contrasts"][f"{arm}_vs_P"]
        c28 = eval_mbb["28d"]["contrasts"][f"{arm}_vs_P"]
        sim_robust_p = bool(c14["robust_positive_sim"] and c28["robust_positive_sim"])
        sim_robust_ctrl = True
        if arm in ("D", "R", "F", "H"):
            sim_robust_ctrl = bool(
                mbb_fwd_adv["14d"]["contrasts"][f"{arm}_vs_CTRL_CONST_SYNC"]["robust_positive_sim"]
                and mbb_fwd_adv["28d"]["contrasts"][f"{arm}_vs_CTRL_CONST_SYNC"][
                    "robust_positive_sim"
                ]
            )

        adv_beats_all = raw_delta_adv > 0.0 and em_mean_adv > 0.0 and ctrl_mr_pos and ctrl_cs_pos
        if (
            adv_beats_all
            and base_agrees
            and yrs_ok
            and tail_ok
            and sim_robust_p
            and sim_robust_ctrl
        ):
            verdict = "PROMOTE_ROBUST_DEV"
            b1_shortlist.append(arm)
        elif adv_beats_all and base_agrees and yrs_ok and tail_ok:
            verdict = "INCONCLUSIVE_EXPLORATORY"
        else:
            verdict = "DROP"

        arm_reports[arm] = {
            "family_id": arm,
            "primary_eval_window": "2023_2026_full" if is_full_support else "2024_2026_forward",
            "verdict": verdict,
            "gates": {
                "adv_raw_positive_vs_P": raw_delta_adv > 0.0,
                "adv_exposure_matched_positive_vs_P": em_mean_adv > 0.0,
                "adv_positive_vs_matched_risk_ctrl": ctrl_mr_pos,
                "adv_positive_vs_const_sync_ctrl": ctrl_cs_pos,
                "base_direction_agrees": base_agrees,
                "years_improved_pass": yrs_ok,
                "years_improved": int(vs_p_adv["periods_improved"]),
                "years_required": min_yrs,
                "top_decile_retention_ge_85pct": tail_ok,
                "sim_mbb_14d_28d_positive_vs_P": sim_robust_p,
                "sim_mbb_14d_28d_positive_vs_const_sync": sim_robust_ctrl,
            },
            "l2_summary_forward_2024_2026": {
                ADV: _summarize_l2_outcomes(fwd_keys, arm_outcomes[arm][ADV]),
                BASE: _summarize_l2_outcomes(fwd_keys, arm_outcomes[arm][BASE]),
            },
            "l2_summary_whole_calendar_2023_2026": {
                ADV: _summarize_l2_outcomes(all_keys, arm_outcomes[arm][ADV]),
                BASE: _summarize_l2_outcomes(all_keys, arm_outcomes[arm][BASE]),
            },
            "exposure_matched_delta_vs_P": {
                "adv_mean_r_per_opp": em_mean_adv,
                "base_mean_r_per_opp": em_mean_base,
                "adv_sum_r": float(em_delta_adv.sum()),
            },
            "paired_vs_P_primary_adv": vs_p_adv,
            "paired_vs_P_primary_base": vs_p_base,
            "paired_vs_P_forward_adv": vs_p_fwd_adv,
            "paired_vs_matched_risk_ctrl_adv": vs_mr_adv,
            "paired_vs_const_sync_ctrl_adv": vs_cs_adv,
            "mbb_14d_vs_P": c14,
            "mbb_28d_vs_P": c28,
            "mbb_14d_vs_const_sync": (
                mbb_fwd_adv["14d"]["contrasts"][f"{arm}_vs_CTRL_CONST_SYNC"]
                if arm in ("D", "R", "F", "H")
                else None
            ),
            "mbb_28d_vs_const_sync": (
                mbb_fwd_adv["28d"]["contrasts"][f"{arm}_vs_CTRL_CONST_SYNC"]
                if arm in ("D", "R", "F", "H")
                else None
            ),
            "mbb_14d_vs_matched_risk": (
                mbb_fwd_adv["14d"]["contrasts"][f"{arm}_vs_CTRL_MATCHED_RISK"]
                if arm in ("D", "R", "F", "H")
                else None
            ),
            "mbb_28d_vs_matched_risk": (
                mbb_fwd_adv["28d"]["contrasts"][f"{arm}_vs_CTRL_MATCHED_RISK"]
                if arm in ("D", "R", "F", "H")
                else None
            ),
        }

        ledger.log(
            event="b1_primary_family_eval",
            stage="B1",
            family_id=arm,
            variant_id=f"B1_{arm}",
            charge_if_new_family=True,
            verdict=verdict,
            details={
                "primary_window": arm_reports[arm]["primary_eval_window"],
                "adv_raw_delta_mean_r": raw_delta_adv,
                "adv_exposure_matched_delta_mean_r": em_mean_adv,
                "base_raw_delta_mean_r": raw_delta_base,
                "t14_vs_P": c14["t_stat"],
                "t28_vs_P": c28["t_stat"],
                "sim_ci95_14d_lo": c14["sim_ci95_lo"],
                "sim_ci95_28d_lo": c28["sim_ci95_lo"],
                "top_decile_retention": vs_p_adv["top_decile_retention"]["retention_ratio"],
                "gates": arm_reports[arm]["gates"],
            },
        )

    # Log H explicitly if skipped by pre-economic gate (+0 trials)
    if not h_gate["any_fold_activated"]:
        ledger.log(
            event="b1_conditional_gate_skipped",
            stage="B1",
            family_id="H",
            variant_id="B1_H_INTERSECTION",
            charge_if_new_family=False,
            verdict="SKIPPED_GATE_NOT_MET",
            details=h_gate["fold_gates"],
        )

    # Log diagnostic-only frozen D transfer (+0 since frozen & forward D share family "D")
    d_frozen_vs_p_all = paired_slice_breakdowns(
        df_adv_all, "D_FROZEN_DIAG", "P", periods=ALL_PERIODS
    )
    d_frozen_vs_p_fwd = paired_slice_breakdowns(
        df_adv_fwd, "D_FROZEN_DIAG", "P", periods=FORWARD_PERIODS
    )
    ledger.log(
        event="b1_frozen_d_diagnostic_transfer",
        stage="B1",
        family_id="D",
        variant_id="B1_D_FROZEN_DIAGNOSTIC_ONLY",
        charge_if_new_family=True,  # already charged by D above -> +0
        verdict="DIAGNOSTIC_ONLY_NON_CAUSAL",
        details={
            "all_calendar_delta_sum_r": d_frozen_vs_p_all["overall"]["delta_sum_r"],
            "forward_delta_sum_r": d_frozen_vs_p_fwd["overall"]["delta_sum_r"],
        },
    )

    # 9. Mandatory 2023 warm-up sensitivity (q85/q89/q90 attribution only) & 2024 vs 2025/2026 stability
    def _q_diag(col: str, q_label: str, hi_arr: np.ndarray) -> dict[str, Any]:
        bd = paired_slice_breakdowns(df_adv_fwd, col, "P", periods=FORWARD_PERIODS)
        hi_fwd = hi_arr[fwd_mask]
        p_r_fwd = df_adv_fwd["P"].to_numpy(float)
        return {
            "quantile": q_label,
            "is_primary": q_label == "q89",
            "hi_count_forward": int(np.sum(hi_fwd)),
            "hi_p_mean_r_mod": float(np.mean(p_r_fwd[hi_fwd])) if np.any(hi_fwd) else None,
            "delta_sum_r_vs_P": bd["overall"]["delta_sum_r"],
            "delta_mean_r_vs_P": bd["overall"]["delta_mean_r"],
            "by_period_delta_sum_r": {
                p: bd["by_period"][p]["delta_sum_r"] for p in FORWARD_PERIODS
            },
        }

    d_warmup_diagnostics = {
        "note": "Attribution ONLY for small 2023 warm-up (~50 pilot cases, ~45 valid Sol). q89 remains sole primary rule; zero retuning.",
        "quantile_sensitivity_attribution_only": {
            "q85": _q_diag("D_Q85_DIAG", "q85", d_fwd["hi_q85"]),
            "q89_primary": _q_diag("D", "q89", d_fwd["hi_q89"]),
            "q90": _q_diag("D_Q90_DIAG", "q90", d_fwd["hi_q90"]),
        },
        "sample_growth_stability_2024_vs_2025_2026": {
            "weight_cosine_similarity": d_fwd["weight_stability"],
            "by_fold": {
                fn: {
                    "train_teacher_n": d_fwd["folds"][fn]["train_teacher_n"],
                    "train_sol_valid_n": d_fwd["folds"][fn]["train_sol_valid_n"],
                    "hi_n_q89": d_fwd["folds"][fn]["hi_n_q89"],
                    "thr_q89": d_fwd["folds"][fn]["thr_q89"],
                    "oof_teacher_fit": d_fwd["folds"][fn]["oof_teacher_fit"],
                    "oof_market_brier": d_fwd["folds"][fn]["oof_market_l1"].get("brier"),
                    "oof_market_hi_prec": d_fwd["folds"][fn]["oof_market_l1"].get(
                        "hi_precision_y4h_pos"
                    ),
                    "adv_delta_sum_r_vs_P": arm_reports["D"]["paired_vs_P_primary_adv"][
                        "by_period"
                    ][fn]["delta_sum_r"],
                    "adv_delta_sum_r_vs_const_sync": arm_reports["D"][
                        "paired_vs_const_sync_ctrl_adv"
                    ]["by_period"][fn]["delta_sum_r"],
                }
                for fn in FORWARD_PERIODS
            },
            "year_2024_vs_2025_2026_pooled": {
                "2024_delta_sum_r_vs_P": arm_reports["D"]["paired_vs_P_primary_adv"]["by_period"][
                    "2024"
                ]["delta_sum_r"],
                "2025_2026_delta_sum_r_vs_P": (
                    arm_reports["D"]["paired_vs_P_primary_adv"]["by_period"]["2025"]["delta_sum_r"]
                    + arm_reports["D"]["paired_vs_P_primary_adv"]["by_period"]["2026_stub"][
                        "delta_sum_r"
                    ]
                ),
            },
        },
    }

    # Conditional breakdowns of D vs R vs F vs P by sync, asset, volatility rank
    cond_breakdowns = _conditional_b1_breakdowns(df_adv_fwd, ("P", "D", "R", "F"))

    # Assemble causal D-HI maps for B2
    d_fwd_hi_map = {
        k: bool(oms_all[i] >= FOLD_2024_START_MS and d_fwd["hi_q89"][i])
        for i, k in enumerate(all_keys)
    }
    d_frozen_hi_map = {k: bool(d_frozen_hi[i]) for i, k in enumerate(all_keys)}

    report = {
        "schema": "r22.v22.b1.signal.v1",
        "contract": B1_MANIFEST_CONTRACT,
        "feature_and_causality_audit": feat_audit,
        "p_baseline_l2": {
            "forward_2024_2026": {
                ADV: _summarize_l2_outcomes(fwd_keys, p_outcomes_by_cost[ADV]),
                BASE: _summarize_l2_outcomes(fwd_keys, p_outcomes_by_cost[BASE]),
            },
            "whole_calendar_2023_2026": {
                ADV: _summarize_l2_outcomes(all_keys, p_outcomes_by_cost[ADV]),
                BASE: _summarize_l2_outcomes(all_keys, p_outcomes_by_cost[BASE]),
            },
        },
        "l1_predictive_separation": {
            "D_teacher_fit_oof": d_fwd["l1_teacher_fit_oof"],
            "D_teacher_fit_pilot_reference": d_fwd["l1_teacher_fit_pilot_reference"],
            "D_market_fit_forward": d_fwd["l1_market_fit_forward"],
            "R_market_fit_forward": r_fwd["l1_market_fit_forward"],
            "F_market_fit_forward": f_fwd["l1_market_fit_forward"],
            "F_sync_only_control_l1": f_fwd["sync_only_control"]["l1_market_fit_forward"],
            "F_ablations_structure_flow_sync": f_fwd["ablations_l1"],
        },
        "d_frozen_reconciliation_diagnostic_only": {
            **d_frozen_reconcile,
            "historical_transfer_to_P_whole_calendar_adv": d_frozen_vs_p_all,
            "historical_transfer_to_P_forward_adv": d_frozen_vs_p_fwd,
        },
        "d_forward_warmup_and_stability_diagnostics": d_warmup_diagnostics,
        "e_rejection_timing_attribution": {
            ADV: e_stats_adv,
            BASE: e_stats_base,
        },
        "h_conditional_intersection_gate": {
            "status": h_gate["status"],
            "any_fold_activated": h_gate["any_fold_activated"],
            "fold_gates": h_gate["fold_gates"],
        },
        "f_sync_only_l2_control": {
            "adv_vs_P_forward": paired_slice_breakdowns(
                df_adv_fwd, "F_SYNC_ONLY_CTRL", "P", periods=FORWARD_PERIODS
            ),
            "adv_F_vs_F_sync_only_forward": paired_slice_breakdowns(
                df_adv_fwd, "F", "F_SYNC_ONLY_CTRL", periods=FORWARD_PERIODS
            ),
        },
        "l2_arm_results": arm_reports,
        "conditional_breakdowns_D_vs_R_vs_F_vs_P": cond_breakdowns,
        "simultaneous_mbb_forward_adv": mbb_fwd_adv,
        "simultaneous_mbb_whole_calendar_adv": mbb_all_adv,
        "shortlist_for_stage4": b1_shortlist,
    }

    return B1Result(
        feat_df=feat_df,
        d_forward_hi_by_key=d_fwd_hi_map,
        d_frozen_hi_by_key=d_frozen_hi_map,
        p_outcomes_by_cost=p_outcomes_by_cost,
        report=report,
    )
