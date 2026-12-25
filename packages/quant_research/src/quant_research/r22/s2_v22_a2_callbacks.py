"""Composable Policy Callbacks & Stage-1 Surviving Rule Mechanisms (R2.2 Stage 2 Deliverable A2).

Implements lean, direct callbacks over ``s2_v22_a2_engine.PolicyCallbacks`` for the 3 surviving
Stage-1 rule mechanisms (Stage-1 refuted ``Xfast-1H`` and ``CLK_R_MAX`` are explicitly excluded):
  - ``ALPHA-01`` (Clock-Level R): ``CLK_R_ANY_HI_UNI125`` and ``CLK_R_MEAN`` with strict expanding
    calendar-year causal ``q89`` thresholds (``origin_ms + 74h10m < fold_start_ms``), 2023 warm-up
    fallback to ``P``, ``1.25x`` uniform uplift on eligible ``sync >= 2`` same-side batches clipped
    at ``2.5%`` per trade, plus matching ``const_sync`` controls.
  - ``ALPHA-02`` (Xfast Original ``2x5m``): 2 consecutive completed 5m closes inside the frozen
    prior-12 4H breakout channel + X3 dual-anchor (``signal_close`` and prior completed 4H close),
    preserving immutable hard stop, post-24H ``X3_PROT`` floor/trail, regular 4H X3, and time cap.
  - ``ALPHA-04`` (E Exact ``t+5m`` Entry Confirmation): on rejection bar (``counter_wick > |body|``),
    defers 1 completed 5m bar while untreated ``t_0`` siblings execute normally; at exact ``t+5m``
    (after evolving open positions, cash, funding, stops, and marked NAV/exposure to ``t+5m``),
    expires if original frozen stop crossed or wait-bar close re-enters frozen prior-12 channel,
    else confirms for actionable ``t+5m`` resizing against frozen initial stop and true ``t+5m``
    held + pending exposure.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

import numpy as np

from .._common import ZERO, D, ResearchError, exact
from ..records import LookaheadError
from .s2_v15_exec_contracts import MS_5M
from .s2_v15_exec_kernel import L3Signal
from .s2_v15_exec_tape import Tape5m, to_dec
from .s2_v15_short72_contracts import PURGE_72H_MS
from .s2_v22_a2_engine import (
    DeferredConfirmContext,
    EntryContext,
    EntryDirective,
    ExitContext,
    ExitDirective,
    PolicyCallbacks,
    RiskContext,
)
from .s2_v22_b1_signal import frozen_breakout_channel_12
from .s2_v22_b_stats import FOLD_2024_START_MS, FORWARD_CALENDAR_FOLDS

_ONE = D("1")
_UPLIFT_MULT = D("1.25")
_MAX_INDIV_RISK = D("0.025")

ClockRMode = Literal[
    "CLK_R_ANY_HI_UNI125",
    "CLK_R_MEAN",
    "CONST_SYNC_ANY_HI",
    "CONST_SYNC_MEAN",
]
ALLOWED_CLOCK_R_MODES: frozenset[str] = frozenset(
    {"CLK_R_ANY_HI_UNI125", "CLK_R_MEAN", "CONST_SYNC_ANY_HI", "CONST_SYNC_MEAN"}
)
EXCLUDED_STAGE1_MECHANISMS: frozenset[str] = frozenset({"Xfast-1H", "XFAST_1H", "CLK_R_MAX"})


# ---------------------------------------------------------------------------
# Shared Causal Completed-4H Candle & Frozen Prior-12 Channel Helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CandleStats4H:
    """Strictly causal stats of the completed 4H bar ``[origin_ms - 4H, origin_ms)``."""

    open_px: float
    high_px: float
    low_px: float
    close_px: float
    range_px: float
    counter_wick_px: float
    abs_body_px: float
    is_rejection_bar: bool
    r_score: float  # signed_body/range - counter_wick/range (NaN if range <= 0)


def compute_t0_candle_stats(tape: Tape5m, bar_idx: int, side: int) -> CandleStats4H:
    """Compute completed 4H breakout candle shape strictly from bars ``[bar_idx - 48, bar_idx)``."""
    if bar_idx < 1 or bar_idx >= tape.n_bars:
        raise ResearchError(f"Invalid bar_idx={bar_idx} for tape length {tape.n_bars}")
    k0 = max(0, bar_idx - 48)
    o_px = float(tape.open[k0])
    h_px = float(np.max(tape.high[k0:bar_idx]))
    l_px = float(np.min(tape.low[k0:bar_idx]))
    c_px = float(tape.close[bar_idx - 1])
    rng = h_px - l_px
    counter_wick_px = (h_px - c_px) if side == 1 else (c_px - l_px)
    abs_body_px = abs(c_px - o_px)
    if rng <= 0.0:
        r_score = float("nan")
    else:
        r_score = (((c_px - o_px) * side) - counter_wick_px) / rng
    return CandleStats4H(
        open_px=o_px,
        high_px=h_px,
        low_px=l_px,
        close_px=c_px,
        range_px=rng,
        counter_wick_px=counter_wick_px,
        abs_body_px=abs_body_px,
        is_rejection_bar=bool(counter_wick_px > abs_body_px),
        r_score=r_score,
    )


def resolve_frozen_prior12_channel(
    tape: Tape5m,
    sig: L3Signal,
) -> tuple[Decimal, Decimal]:
    """Resolve frozen prior-12 4H breakout channel ``[t_0 - 52H, t_0 - 4H)`` strictly before T0.

    Falls back to ``(sig.ch12_high, sig.ch12_low)`` ONLY on short synthetic fixtures that lack
    13x48 warmup bars.
    """
    bar_idx = int(sig.bar_idx)
    if bar_idx >= 13 * 48:
        return frozen_breakout_channel_12(tape, bar_idx, int(sig.side))
    if sig.ch12_high is not None and sig.ch12_low is not None:
        return sig.ch12_high, sig.ch12_low
    raise ResearchError(
        f"Cannot resolve frozen prior-12 channel at bar_idx={bar_idx} without ch12 bounds"
    )


# ---------------------------------------------------------------------------
# ALPHA-01: Clock-Level R (CLK_R_ANY_HI_UNI125, CLK_R_MEAN & const_sync controls)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ClockRFoldParams:
    """Strictly causal expanding-year threshold & matching const_sync control for one fold."""

    fold_name: str
    fold_start_ms: int
    fold_end_ms: int
    train_opp_n: int
    train_sync_group_n: int
    thr_any_hi_q89: float
    thr_clk_mean_q89: float
    train_any_hi_sync_rate: float
    train_clk_mean_sync_rate: float
    const_sync_mult_any_hi: Decimal
    const_sync_mult_mean: Decimal


def fit_clock_r_causal_folds(
    tapes: Mapping[str, Tape5m],
    signals: Mapping[str, Sequence[L3Signal]],
    *,
    folds: Sequence[tuple[str, int, int]] = FORWARD_CALENDAR_FOLDS,
    purge_ms: int = PURGE_72H_MS,
) -> dict[str, ClockRFoldParams]:
    """Fit expanding calendar-year causal ``q89`` thresholds strictly over ``origin_ms + 74h10m < fold_start``."""
    # Group raw pre-admission signals by (origin_ms, side)
    groups: dict[tuple[int, int], list[tuple[str, float]]] = defaultdict(list)
    all_rows: list[tuple[int, int, str, float]] = []
    for asset, sigs in sorted(signals.items()):
        tape = tapes[asset]
        for sig in sigs:
            oms = int(sig.decision_ms)
            side = int(sig.side)
            st = compute_t0_candle_stats(tape, int(sig.bar_idx), side)
            groups[(oms, side)].append((asset, st.r_score))
            all_rows.append((oms, side, asset, st.r_score))

    if not all_rows:
        raise ResearchError("Cannot fit ALPHA-01 Clock-Level R folds on empty signal set")

    out: dict[str, ClockRFoldParams] = {}
    for fold_name, f_start, f_end in folds:
        # Strict purge inequality: origin_ms + 74h10m < fold_start_ms
        train_opps = [r for r in all_rows if r[0] + purge_ms < f_start]
        test_clocks = {r[0] for r in all_rows if f_start <= r[0] < f_end}
        train_clocks = {r[0] for r in train_opps}
        if train_clocks & test_clocks:
            raise LookaheadError(f"ALPHA-01 cross-fold clock overlap in fold {fold_name}")

        finite_r = [r[3] for r in train_opps if math.isfinite(r[3])]
        if not finite_r:
            raise ResearchError(f"ALPHA-01 empty mature training set for fold {fold_name}")
        thr_any = float(np.quantile(np.asarray(finite_r, dtype=np.float64), 0.89))

        # Collect prior mature sync >= 2 clock-side groups with finite member scores
        train_sync_groups: list[tuple[int, int, list[float], float]] = []
        for (oms, side), members in groups.items():
            if oms + purge_ms >= f_start or len(members) < 2:
                continue
            vals = [m[1] for m in members]
            if all(math.isfinite(v) for v in vals):
                train_sync_groups.append((oms, side, vals, float(np.mean(vals))))

        if not train_sync_groups:
            raise ResearchError(f"ALPHA-01 empty mature sync>=2 group set for fold {fold_name}")

        group_means = np.asarray([g[3] for g in train_sync_groups], dtype=np.float64)
        thr_mean = float(np.quantile(group_means, 0.89))

        # Opportunity-weighted sync>=2 trigger rate for matching const_sync controls
        tot_sync_opps = sum(len(g[2]) for g in train_sync_groups)
        any_hi_opps = sum(len(g[2]) for g in train_sync_groups if any(v >= thr_any for v in g[2]))
        mean_hi_opps = sum(len(g[2]) for g in train_sync_groups if g[3] >= thr_mean)

        rate_any = any_hi_opps / tot_sync_opps if tot_sync_opps > 0 else 0.0
        rate_mean = mean_hi_opps / tot_sync_opps if tot_sync_opps > 0 else 0.0

        out[fold_name] = ClockRFoldParams(
            fold_name=fold_name,
            fold_start_ms=f_start,
            fold_end_ms=f_end,
            train_opp_n=len(finite_r),
            train_sync_group_n=len(train_sync_groups),
            thr_any_hi_q89=thr_any,
            thr_clk_mean_q89=thr_mean,
            train_any_hi_sync_rate=rate_any,
            train_clk_mean_sync_rate=rate_mean,
            const_sync_mult_any_hi=D(f"{1.0 + 0.25 * rate_any:.12f}"),
            const_sync_mult_mean=D(f"{1.0 + 0.25 * rate_mean:.12f}"),
        )
    return out


@dataclass
class ClockLevelRRiskPolicy:
    """ALPHA-01 causal Clock-Level R RiskPolicy callback (``CLK_R_ANY_HI_UNI125`` / ``CLK_R_MEAN``)."""

    mode: ClockRMode
    fold_params: Mapping[str, ClockRFoldParams]
    warmup_end_ms: int = FOLD_2024_START_MS
    uplift_mult: Decimal = _UPLIFT_MULT
    max_trade_risk: Decimal = _MAX_INDIV_RISK
    # Audit telemetry
    clocks_evaluated: int = 0
    warmup_p_fallbacks: int = 0
    missing_p_fallbacks: int = 0
    uplifted_batches: int = 0
    uplifted_opportunities: int = 0

    def __post_init__(self) -> None:
        if self.mode in EXCLUDED_STAGE1_MECHANISMS:
            raise ResearchError(f"{self.mode} was refuted in Stage 1 and is excluded")
        if self.mode not in ALLOWED_CLOCK_R_MODES:
            raise ResearchError(
                f"Unsupported Clock-Level R mode: {self.mode!r}; allowed={sorted(ALLOWED_CLOCK_R_MODES)}"
            )

    def _fold_for_ms(self, now_ms: int) -> ClockRFoldParams | None:
        if now_ms < self.warmup_end_ms:
            return None
        for fp in self.fold_params.values():
            if fp.fold_start_ms <= now_ms < fp.fold_end_ms:
                return fp
        return None

    @exact
    def adjust_batch_targets(
        self,
        ctx: RiskContext,
        base_targets: dict[str, Decimal],
    ) -> dict[str, Decimal]:
        self.clocks_evaluated += 1
        fp = self._fold_for_ms(ctx.now_ms)
        if fp is None:
            self.warmup_p_fallbacks += 1
            return base_targets

        out = dict(base_targets)
        by_side: dict[int, list[str]] = defaultdict(list)
        for a, sig in sorted(ctx.batch_signals.items()):
            by_side[int(sig.side)].append(a)

        for side, members in by_side.items():
            # Uplift applies strictly to eligible sync >= 2 same-side batches
            if len(members) < 2:
                continue
            if self.mode == "CONST_SYNC_ANY_HI":
                for a in members:
                    out[a] = min(base_targets[a] * fp.const_sync_mult_any_hi, self.max_trade_risk)
                self.uplifted_batches += 1
                self.uplifted_opportunities += len(members)
                continue
            if self.mode == "CONST_SYNC_MEAN":
                for a in members:
                    out[a] = min(base_targets[a] * fp.const_sync_mult_mean, self.max_trade_risk)
                self.uplifted_batches += 1
                self.uplifted_opportunities += len(members)
                continue

            r_vals = [
                compute_t0_candle_stats(ctx.tapes[a], int(ctx.batch_signals[a].bar_idx), side).r_score
                for a in members
            ]
            if not all(math.isfinite(v) for v in r_vals):
                self.missing_p_fallbacks += 1
                continue

            if self.mode == "CLK_R_ANY_HI_UNI125":
                triggered = any(v >= fp.thr_any_hi_q89 for v in r_vals)
            else:  # CLK_R_MEAN
                triggered = float(np.mean(r_vals)) >= fp.thr_clk_mean_q89

            if triggered:
                self.uplifted_batches += 1
                self.uplifted_opportunities += len(members)
                for a in members:
                    out[a] = min(base_targets[a] * self.uplift_mult, self.max_trade_risk)
        return out

    def summary(self) -> dict[str, Any]:
        return {
            "mechanism": "ALPHA-01",
            "mode": self.mode,
            "clocks_evaluated": self.clocks_evaluated,
            "warmup_p_fallbacks": self.warmup_p_fallbacks,
            "missing_p_fallbacks": self.missing_p_fallbacks,
            "uplifted_batches": self.uplifted_batches,
            "uplifted_opportunities": self.uplifted_opportunities,
            "folds": {
                k: {
                    "train_opp_n": v.train_opp_n,
                    "train_sync_group_n": v.train_sync_group_n,
                    "thr_any_hi_q89": v.thr_any_hi_q89,
                    "thr_clk_mean_q89": v.thr_clk_mean_q89,
                    "const_sync_mult_any_hi": str(v.const_sync_mult_any_hi),
                    "const_sync_mult_mean": str(v.const_sync_mult_mean),
                }
                for k, v in self.fold_params.items()
            },
        }


# ---------------------------------------------------------------------------
# ALPHA-02: Xfast Original 2x5m Adaptive Exit Callback
# ---------------------------------------------------------------------------


@dataclass
class Xfast2x5mExitPolicy:
    """ALPHA-02 causal ``Xfast`` original ``2x5m`` ExitPolicy callback.

    Triggers on 2 consecutive completed 5m closes inside the frozen prior-12 4H breakout channel
    when BOTH X3 dual-anchor tests fail (against ``signal_close`` and prior completed 4H close).
    Resets streak on recovery strictly outside the channel. Hard stop, post-24H ``X3_PROT``
    floor/trail, regular 4H X3, and hard time cap execute at higher priority in the engine.
    ``Xfast-1H`` was refuted in Stage 1 and is excluded.
    """

    required_consecutive_5m: int = 2
    triggers_count: int = 0
    trigger_events: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.required_consecutive_5m != 2:
            raise ResearchError(
                "ALPHA-02 Xfast supports only original 2x5m persistence (required_consecutive_5m=2); "
                "Xfast-1H was refuted in Stage 1 and is excluded"
            )

    @exact
    def on_bar_close(self, ctx: ExitContext) -> ExitDirective | None:
        ep = ctx.episode
        if ep.qty == ZERO or ctx.now_ms <= ep.origin_ms or ctx.now_ms >= ep.cap_ms:
            return None

        # Resolve and cache exact frozen prior-12 4H breakout channel on the episode
        ch = ep.cb_state.get("xfast_prior12_ch")
        if ch is None:
            ch = resolve_frozen_prior12_channel(ctx.tape, ep.signal)
            ep.cb_state["xfast_prior12_ch"] = ch
        ch_high, ch_low = ch

        inside = (ctx.bar_close <= ch_high) if ep.side == 1 else (ctx.bar_close >= ch_low)
        if not inside:
            ep.cb_state["inside_channel_streak"] = 0
            return None

        streak = int(ep.cb_state.get("inside_channel_streak", 0)) + 1
        ep.cb_state["inside_channel_streak"] = streak
        if streak < self.required_consecutive_5m:
            return None

        s = Decimal(ep.side)
        both_anchors_fail = (
            s * (ctx.bar_close - ep.signal_close) <= ZERO
            and s * (ctx.bar_close - ctx.prev_4h_close) <= ZERO
        )
        if both_anchors_fail:
            ep.cb_state["xfast_triggered"] = True
            ep.cb_state["xfast_trigger_ms"] = ctx.now_ms
            self.triggers_count += 1
            self.trigger_events.append(
                {
                    "asset": ep.asset,
                    "origin_ms": ep.origin_ms,
                    "trigger_ms": ctx.now_ms,
                    "side": ep.side,
                    "bar_close": str(ctx.bar_close),
                    "signal_close": str(ep.signal_close),
                    "prev_4h_close": str(ctx.prev_4h_close),
                }
            )
            return ExitDirective(should_exit=True, reason="XFAST_2", passive_eligible=True)
        return None

    def summary(self) -> dict[str, Any]:
        return {
            "mechanism": "ALPHA-02",
            "mode": "XFAST_2X5M",
            "triggers_count": self.triggers_count,
        }


# ---------------------------------------------------------------------------
# ALPHA-04: E Exact t+5m Rejection Entry Confirmation Callback
# ---------------------------------------------------------------------------


@dataclass
class RejectionConfirmEntryPolicy:
    """ALPHA-04 causal ``E`` EntryPolicy callback (exact ``t+5m`` confirmation on rejection bars).

    At ``t_0``: if completed 4H breakout bar has ``counter_wick > abs(body)``, defer 1 completed
    5m bar to ``t_0 + 5m`` while untreated ``t_0`` siblings execute normally.
    At exact ``t_0 + 5m`` (after open positions, cash, funding, stops, and marked NAV/exposure
    have evolved to ``t_0 + 5m``): expire if frozen initial stop was crossed during wait bar OR
    wait-bar close re-entered frozen prior-12 channel; otherwise admit for actionable ``t+5m``
    resizing against frozen initial stop and true ``t+5m`` held + pending exposure.
    """

    untreated_count: int = 0
    deferred_count: int = 0
    expired_stop_crossed: int = 0
    expired_channel_reentry: int = 0
    confirmed_count: int = 0

    @exact
    def on_clock(self, ctx: EntryContext) -> EntryDirective:
        st = compute_t0_candle_stats(ctx.tape, int(ctx.signal.bar_idx), int(ctx.signal.side))
        if not st.is_rejection_bar:
            self.untreated_count += 1
            return EntryDirective(action="ADMIT", reason="E_UNTREATED")
        ch_high, ch_low = resolve_frozen_prior12_channel(ctx.tape, ctx.signal)
        self.deferred_count += 1
        return EntryDirective(
            action="DEFER",
            defer_until_ms=ctx.now_ms + MS_5M,
            reason="E_REJECTION_WAIT_5M",
            meta={"ch12_high": ch_high, "ch12_low": ch_low},
        )

    @exact
    def on_deferred_confirm(self, ctx: DeferredConfirmContext) -> EntryDirective:
        d = ctx.deferred
        k_wait = int(d.signal.bar_idx)
        w_low = to_dec(ctx.tape.low[k_wait])
        w_high = to_dec(ctx.tape.high[k_wait])
        w_close = to_dec(ctx.tape.close[k_wait])

        # 1) Expire if frozen initial stop was crossed during the 5m wait bar
        stop_crossed = (w_low <= d.frozen_stop) if d.signal.side == 1 else (w_high >= d.frozen_stop)
        if stop_crossed:
            self.expired_stop_crossed += 1
            return EntryDirective(action="SKIP", reason="E_WAIT_STOP_CROSSED")

        # 2) Expire if wait-bar close re-entered frozen prior-12 4H breakout channel
        still_beyond = (w_close > d.ch12_high) if d.signal.side == 1 else (w_close < d.ch12_low)
        if not still_beyond:
            self.expired_channel_reentry += 1
            return EntryDirective(action="SKIP", reason="E_WAIT_CHANNEL_REENTRY")

        self.confirmed_count += 1
        return EntryDirective(action="ADMIT", reason="E_CONFIRMED_5M")

    def summary(self) -> dict[str, Any]:
        return {
            "mechanism": "ALPHA-04",
            "mode": "E_EXACT_T_PLUS_5M",
            "untreated_count": self.untreated_count,
            "deferred_count": self.deferred_count,
            "expired_stop_crossed": self.expired_stop_crossed,
            "expired_channel_reentry": self.expired_channel_reentry,
            "confirmed_count": self.confirmed_count,
        }


# ---------------------------------------------------------------------------
# Convenience Builders
# ---------------------------------------------------------------------------


def build_alpha01_callbacks(
    mode: ClockRMode,
    tapes: Mapping[str, Tape5m],
    signals: Mapping[str, Sequence[L3Signal]],
    *,
    fold_params: Mapping[str, ClockRFoldParams] | None = None,
) -> tuple[PolicyCallbacks, ClockLevelRRiskPolicy]:
    fp = fold_params if fold_params is not None else fit_clock_r_causal_folds(tapes, signals)
    pol = ClockLevelRRiskPolicy(mode=mode, fold_params=fp)
    return PolicyCallbacks(risk=pol), pol


def build_alpha02_callbacks() -> tuple[PolicyCallbacks, Xfast2x5mExitPolicy]:
    pol = Xfast2x5mExitPolicy()
    return PolicyCallbacks(exit=pol), pol


def build_alpha04_callbacks() -> tuple[PolicyCallbacks, RejectionConfirmEntryPolicy]:
    pol = RejectionConfirmEntryPolicy()
    return PolicyCallbacks(entry=pol), pol


__all__ = [
    "ALLOWED_CLOCK_R_MODES",
    "EXCLUDED_STAGE1_MECHANISMS",
    "CandleStats4H",
    "ClockLevelRRiskPolicy",
    "ClockRFoldParams",
    "ClockRMode",
    "RejectionConfirmEntryPolicy",
    "Xfast2x5mExitPolicy",
    "build_alpha01_callbacks",
    "build_alpha02_callbacks",
    "build_alpha04_callbacks",
    "compute_t0_candle_stats",
    "fit_clock_r_causal_folds",
    "resolve_frozen_prior12_channel",
]
