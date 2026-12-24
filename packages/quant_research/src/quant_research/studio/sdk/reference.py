"""Runnable V2 Strategy Policies, Comparators, Rolling ModelRef Vintage Adapter, and causal rotation.

All policies implement the accepted PACK-1 V2 callback interface:
    decide(view: AsofMarketView, state: FilledAccountState, model_ref: ModelRef | None)
        -> Sequence[TargetOrderIntent]

Strict invariants:
- Purely causal exogenous signals computed strictly from data available <= decision_ms (< W).
- Stateless across accounts/arms (or isolated strictly by state.account_id), evolving from
  account-local FilledAccountState.positions and initial_capital_usdt.
- Target units frozen before release from view.reference_prices[sym] (never future fill open).
- Ex-ante calendar completion check via can_complete_before_end() + unconditional terminal safety
  exit before authorized_end_ms so every replay closes flat cleanly without fabricated end fills.
- Precommitted positive initial_risk_usdt attached to every opening intent for exact R / R/DD.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from ...step4.dev_loader import DEV_CUTOFF_MS
from ...step4.lanes.common import (
    FIVE_MIN_MS,
    HOUR_MS,
    AsofMarketView,
    FilledAccountState,
    ModelRef,
    TargetOrderIntent,
    can_complete_before_end,
)
from ..data import MAJORS_3, sha256_json

EPS: float = 1e-12
DAY_MS: int = 24 * HOUR_MS


def make_terminal_safety_decide(
    terminal_buffer_ms: int = 2 * HOUR_MS,
) -> Any:
    """Unconditional safety callback ensuring clean terminal flat before authorized_end_ms."""

    def _safety(view: AsofMarketView, state: FilledAccountState) -> list[TargetOrderIntent]:
        dec_ms = int(view.decision_ms)
        if dec_ms < int(view.authorized_end_ms) - int(terminal_buffer_ms):
            return []
        intents: list[TargetOrderIntent] = []
        for sym, pos in sorted(state.positions.items()):
            if abs(pos.signed_units) <= 1e-12:
                continue
            intents.append(
                TargetOrderIntent(
                    intent_id=f"SAFETY_TERM:{state.account_id}:{sym}:{dec_ms}",
                    group_id=f"SAFETY_TERM:{dec_ms}",
                    symbol=sym,
                    target_units=0.0,
                    decision_ms=dec_ms,
                    release_ms=dec_ms,
                    reason="terminal_flat_before_authorized_end",
                    role="terminal",
                    sleeve="safety",
                    cohort_id=pos.cohort_id,
                    reduction_fraction=1.0,
                    reference_price=view.reference_prices.get(sym),
                    priority=1000.0,
                )
            )
        return intents

    return _safety


def _compute_majors_features_from_panel(
    panel_1h: pd.DataFrame,
    symbols: Sequence[str],
) -> dict[str, pd.DataFrame]:
    """Build per-symbol strictly causal 1h feature frames from the shared 1h panel."""
    out: dict[str, pd.DataFrame] = {}
    for sym in symbols:
        df = (
            panel_1h.loc[panel_1h["symbol"] == sym]
            .sort_values("decision_ms", kind="mergesort")
            .reset_index(drop=True)
            .copy()
        )
        ok = (
            df["venue_tradable"].fillna(False).astype(bool)
            & df["bar_valid"].fillna(False).astype(bool)
            & (~df["hard_ceiling_vetoed"].fillna(False).astype(bool))
            & (df["close"] > 0.0)
        )
        cc = pd.Series(np.where(ok, df["close"].to_numpy(dtype="float64"), np.nan), index=df.index)
        hi = pd.Series(np.where(ok, df["high"].to_numpy(dtype="float64"), np.nan), index=df.index)
        lo = pd.Series(np.where(ok, df["low"].to_numpy(dtype="float64"), np.nan), index=df.index)
        log_c = np.log(cc)
        r1 = log_c.diff()
        vol_7d = (r1.rolling(168, min_periods=48).std() * math.sqrt(24.0)).clip(lower=0.005)
        vol_7d = vol_7d.fillna(0.03)

        rv5 = pd.Series(df["rv_5m"].to_numpy(dtype="float64"), index=df.index)
        gk5 = pd.Series(df["gk_5m"].to_numpy(dtype="float64"), index=df.index)
        rv12 = rv5.rolling(12, min_periods=12).sum()
        rv168 = rv5.rolling(168, min_periods=84).sum()
        gk12 = gk5.rolling(12, min_periods=12).sum()
        gk168 = gk5.rolling(168, min_periods=84).sum()
        rv_term_12 = np.sqrt(
            np.maximum(rv12, 0.0) / (np.maximum(rv168, 0.0) * (12.0 / 168.0) + EPS)
        )
        gk_term_12 = np.sqrt(
            np.maximum(gk12, 0.0) / (np.maximum(gk168, 0.0) * (12.0 / 168.0) + EPS)
        )
        rv12_pmin48 = rv_term_12.shift(12).rolling(48, min_periods=24).min()
        gk12_pmin48 = gk_term_12.shift(12).rolling(48, min_periods=24).min()

        hi12 = hi.rolling(12, min_periods=12).max()
        lo12 = lo.rolling(12, min_periods=12).min()
        clv12 = (2.0 * cc - hi12 - lo12) / (hi12 - lo12 + EPS)
        ret12 = log_c.diff(12)
        er12 = ret12.abs() / (r1.abs().rolling(12, min_periods=12).sum() + EPS)

        df["daily_vol_7d"] = vol_7d
        df["ret_14d"] = log_c.diff(14 * 24)
        df["ret_30d"] = log_c.diff(30 * 24)
        df["rv_term_12"] = rv_term_12
        df["gk_term_12"] = gk_term_12
        df["rv12_pmin48"] = rv12_pmin48
        df["gk12_pmin48"] = gk12_pmin48
        df["clv12"] = clv12
        df["ret12"] = ret12
        df["er12"] = er12
        out[sym] = df
    return out


# =============================================================================
# SYS-A1: Majors Volatility Contraction -> Expansion Breakout (T11)
# =============================================================================


@dataclass(frozen=True, slots=True)
class MajorsRVBreakoutConfig:
    """Configuration for SYS-A1 (RV Term-Structure Contraction -> Expansion Breakout)."""

    policy_id: str = "SYS_A1_MAJORS_RV_BREAKOUT_7D"
    symbols: tuple[str, ...] = MAJORS_3
    hold_hours: int = 168  # 7d fixed hold (or opposite flip)
    quiet_thresh: float = 0.78
    rv_expand_thresh: float = 1.15
    gk_expand_thresh: float = 1.10
    er_min: float = 0.42
    clv_min: float = 0.50
    target_daily_vol_per_sym: float = 0.010
    max_leg_leverage: float = 0.80
    allow_long: bool = True
    allow_short: bool = True
    use_quiet_filter: bool = True  # ablation switch
    use_clv_er_filter: bool = True  # ablation switch
    use_vol_sizing: bool = True  # ablation switch (False -> matched fixed notional)
    fixed_notional_weight: float = 0.30
    terminal_buffer_hours: int = 4

    def config_digest(self) -> str:
        return sha256_json(
            {
                "policy_id": self.policy_id,
                "symbols": list(self.symbols),
                "hold_hours": self.hold_hours,
                "quiet_thresh": self.quiet_thresh,
                "rv_expand_thresh": self.rv_expand_thresh,
                "gk_expand_thresh": self.gk_expand_thresh,
                "er_min": self.er_min,
                "clv_min": self.clv_min,
                "target_daily_vol_per_sym": self.target_daily_vol_per_sym,
                "max_leg_leverage": self.max_leg_leverage,
                "allow_long": self.allow_long,
                "allow_short": self.allow_short,
                "use_quiet_filter": self.use_quiet_filter,
                "use_clv_er_filter": self.use_clv_er_filter,
                "use_vol_sizing": self.use_vol_sizing,
                "fixed_notional_weight": self.fixed_notional_weight,
            }
        )


class MajorsRVBreakoutPolicy:
    """Runnable V2 policy for SYS-A1: stateless exogenous signals + account-local position state."""

    def __init__(self, panel_1h: pd.DataFrame, config: MajorsRVBreakoutConfig) -> None:
        self.config = config
        self._feat_by_sym = _compute_majors_features_from_panel(panel_1h, config.symbols)
        # Pre-index strictly causal exogenous triggers and daily_vol by (sym, decision_ms)
        self._trig_by_sym: dict[str, dict[int, int]] = {}
        self._vol_by_sym: dict[str, dict[int, float]] = {}
        self._active_dec_ms: set[int] = set()

        for sym in config.symbols:
            df = self._feat_by_sym[sym]
            q_ok = (
                (
                    (df["rv12_pmin48"] < config.quiet_thresh)
                    | (df["gk12_pmin48"] < config.quiet_thresh)
                )
                if config.use_quiet_filter
                else pd.Series(True, index=df.index)
            )
            e_ok = (df["rv_term_12"] > config.rv_expand_thresh) & (
                df["gk_term_12"] > config.gk_expand_thresh
            )
            if config.use_clv_er_filter:
                lm = (
                    q_ok
                    & e_ok
                    & (df["er12"] >= config.er_min)
                    & (df["clv12"] >= config.clv_min)
                    & (df["ret12"] > 0.0)
                )
                sm = (
                    q_ok
                    & e_ok
                    & (df["er12"] >= config.er_min)
                    & (df["clv12"] <= -config.clv_min)
                    & (df["ret12"] < 0.0)
                )
            else:
                lm = q_ok & e_ok & (df["ret12"] > 0.0)
                sm = q_ok & e_ok & (df["ret12"] < 0.0)

            sig_arr = np.zeros(len(df), dtype="int8")
            if config.allow_long:
                sig_arr[lm.fillna(False).to_numpy(dtype=bool)] = 1
            if config.allow_short:
                sig_arr[sm.fillna(False).to_numpy(dtype=bool)] = -1

            dec_arr = df["decision_ms"].to_numpy(dtype="int64")
            vol_arr = df["daily_vol_7d"].to_numpy(dtype="float64")
            t_map: dict[int, int] = {}
            v_map: dict[int, float] = {}
            for d_ms, s_v, v_v in zip(dec_arr, sig_arr, vol_arr, strict=True):
                di = int(d_ms)
                v_map[di] = float(v_v)
                if s_v != 0:
                    t_map[di] = int(s_v)
                    self._active_dec_ms.add(di)
            self._trig_by_sym[sym] = t_map
            self._vol_by_sym[sym] = v_map

    def dense_decision_timestamps(self, start_ms: int, end_ms: int) -> list[int]:
        """Exact declared hourly UTC decision clock over [start_ms, end_ms)."""
        first = ((int(start_ms) + HOUR_MS - 1) // HOUR_MS) * HOUR_MS
        term_ms = int(end_ms) - int(self.config.terminal_buffer_hours) * HOUR_MS
        cands = set(range(first, int(end_ms), HOUR_MS))
        cands.update(range(max(int(start_ms), term_ms), int(end_ms), HOUR_MS))
        return sorted(cands)

    def candidate_decision_timestamps(
        self,
        start_ms: int,
        end_ms: int,
        *,
        min_capital_usdt: float = 500.0,
        wf_mode: bool = False,
        allowed_symbols_fn: Callable[[int], set[str] | None] | None = None,
    ) -> list[int]:
        """Provably exact reachable-state superset of the declared hourly UTC clock.

        Tracks the full set of reachable states `R ⊆ {FLAT, (side, exp_ms)}` per symbol across
        all possible fill, rounding, skip, untradable-bar, and WF-exclusion outcomes. Omits an
        hourly timestamp `t` ONLY when EVERY reachable state `s ∈ R` is provably a NO-OP in
        `decide()` (i.e. not expired and either `trig == 0` or `s.side == trig`). In particular:
        - When expiry coincides with a same-side trigger (`t == exp_ms` and `trig == side`),
          `decide()` closes to FLAT only, so `R` transitions to `FLAT` and retains `t + 1h`!
        - When target notional is near exchange `min_notional`/`step_size` or `wf_mode=True`,
          `FLAT` remains in `R` so every retry trigger is preserved.
        """
        from .market_rules import APPROX_FILTER_SPECS

        hold_ms = int(self.config.hold_hours) * HOUR_MS
        term_ms = int(end_ms) - int(self.config.terminal_buffer_hours) * HOUR_MS
        first = ((int(start_ms) + HOUR_MS - 1) // HOUR_MS) * HOUR_MS
        cands: set[int] = set()

        for sym in self.config.symbols:
            step_s, _, _, _, minn_s = APPROX_FILTER_SPECS.get(
                sym, ("0.001", "0.01", "0.001", "1000", "100")
            )
            step_f = float(step_s)
            min_not = float(minn_s)

            df = self._feat_by_sym[sym]
            dec_arr = df["decision_ms"].to_numpy(dtype="int64")
            ok_arr = (
                df["venue_tradable"].fillna(False).astype(bool)
                & df["bar_valid"].fillna(False).astype(bool)
                & (~df["hard_ceiling_vetoed"].fillna(False).astype(bool))
            ).to_numpy(dtype=bool)
            close_arr = df["close"].to_numpy(dtype="float64")
            ok_map = {int(d): bool(v) for d, v in zip(dec_arr, ok_arr, strict=True)}
            px_map = {int(d): float(c) for d, c in zip(dec_arr, close_arr, strict=True)}
            t_map = self._trig_by_sym[sym]
            v_map = self._vol_by_sym[sym]

            # Reachable states for sym: (side, exp_ms); (0, -1) = FLAT
            reachable: set[tuple[int, int]] = {(0, -1)}

            for t in range(first, term_ms, HOUR_MS):
                trig = t_map.get(t, 0)
                if trig != 0 and allowed_symbols_fn is not None:
                    allowed = allowed_symbols_fn(t)
                    if allowed is not None and sym not in allowed:
                        trig = 0
                # Check whether ANY reachable state can emit an intent at hour t
                can_act = False
                for s, ex in reachable:
                    if s != 0 and ex <= t:
                        can_act = True
                        break
                    if trig != 0 and (s == 0 or s == -trig):
                        can_act = True
                        break
                if not can_act:
                    continue

                cands.add(t)
                can_open_time = (t + 2 * HOUR_MS < term_ms) and can_complete_before_end(
                    t,
                    hold_ms=min(hold_ms, max(0, term_ms - t)),
                    authorized_end_ms=int(end_ms),
                )
                v_ok = ok_map.get(t, False)
                px = px_map.get(t, 0.0)
                dv = v_map.get(t, 0.03)
                w = (
                    min(
                        self.config.max_leg_leverage,
                        self.config.target_daily_vol_per_sym / max(0.005, dv),
                    )
                    if self.config.use_vol_sizing
                    else self.config.fixed_notional_weight
                )
                notional = w * float(min_capital_usdt)
                # Account for floor-to-step quantization AND up to 15% adverse price move between
                # decision close and next-5m fill open (e.g. BTC=$95k, step=0.001, 1.87 steps floors
                # to 1 step = $95 < $100 min_notional and skips in EXECUTION mode!).
                steps_cons = (
                    math.floor((0.85 * notional) / (step_f * px))
                    if (step_f > 0.0 and math.isfinite(px) and px > 0.0)
                    else 0
                )
                definitely_fillable = (
                    (not wf_mode)
                    and v_ok
                    and math.isfinite(px)
                    and px > 0.0
                    and can_open_time
                    and steps_cons >= 1
                    and (steps_cons * step_f * px) >= 1.15 * min_not
                )

                nxt: set[tuple[int, int]] = set()
                for s, ex in reachable:
                    if s == 0:
                        if trig != 0 and can_open_time and v_ok and math.isfinite(px) and px > 0.0:
                            nxt.add((trig, t + hold_ms))
                            if not definitely_fillable:
                                nxt.add((0, -1))
                        else:
                            nxt.add((0, -1))
                    else:
                        if trig == -s and can_open_time and v_ok and math.isfinite(px) and px > 0.0:
                            # Opposite flip
                            nxt.add((-s, t + hold_ms))
                            if not definitely_fillable:
                                nxt.add((0, -1))
                                nxt.add((s, ex))
                        elif ex <= t:
                            # Fixed-hold expiry: closes to FLAT ONLY (does NOT open same-side on bar t!)
                            nxt.add((0, -1))
                            if not v_ok:
                                nxt.add((s, ex))
                        else:
                            nxt.add((s, ex))
                reachable = nxt

        cands.update(range(max(int(start_ms), term_ms), int(end_ms), HOUR_MS))
        return sorted(cands)

    def _compute_target_units(
        self, sym: str, side: int, ref_px: float, dec_ms: int, capital: float
    ) -> tuple[float, float]:
        dv = self._vol_by_sym[sym].get(dec_ms, 0.03)
        if self.config.use_vol_sizing:
            w = min(
                self.config.max_leg_leverage, self.config.target_daily_vol_per_sym / max(0.005, dv)
            )
        else:
            w = self.config.fixed_notional_weight
        notional = w * capital
        units = float(side) * (notional / ref_px)
        init_risk_usdt = notional * dv
        return units, init_risk_usdt

    def decide(
        self,
        view: AsofMarketView,
        state: FilledAccountState,
        model_ref: ModelRef | None,
        *,
        allowed_symbols: set[str] | None = None,
    ) -> list[TargetOrderIntent]:
        _ = model_ref
        dec_ms = int(view.decision_ms)
        hold_ms = int(self.config.hold_hours) * HOUR_MS
        term_cutoff = int(view.authorized_end_ms) - int(self.config.terminal_buffer_hours) * HOUR_MS
        intents: list[TargetOrderIntent] = []

        for sym in self.config.symbols:
            pos = state.positions.get(sym)
            has_pos = pos is not None and abs(pos.signed_units) > 1e-12
            cur_side = (1 if pos.signed_units > 0 else -1) if has_pos and pos is not None else 0

            # Terminal flat check before authorized_end_ms
            if dec_ms >= term_cutoff:
                if has_pos and pos is not None:
                    intents.append(
                        TargetOrderIntent(
                            intent_id=f"{self.config.policy_id}:{state.account_id}:TERM:{sym}:{dec_ms}",
                            group_id=f"TERM:{dec_ms}",
                            symbol=sym,
                            target_units=0.0,
                            decision_ms=dec_ms,
                            release_ms=dec_ms,
                            reason="terminal_flat",
                            role="terminal",
                            sleeve=self.config.policy_id,
                            cohort_id=pos.cohort_id,
                            reduction_fraction=1.0,
                            reference_price=view.reference_prices.get(sym),
                        )
                    )
                continue

            trig = self._trig_by_sym[sym].get(dec_ms, 0)
            if allowed_symbols is not None and sym not in allowed_symbols:
                trig = 0

            # Check expiry of held position (based on account-local exposure_age_ms!)
            expired = (
                has_pos and pos is not None and (int(pos.exposure_age_ms) >= hold_ms - FIVE_MIN_MS)
            )
            venue_ok = bool(view.venue_status.get(sym) and view.venue_status[sym].venue_tradable)
            ref_px = view.reference_prices.get(sym)
            can_enter = (
                trig != 0
                and venue_ok
                and ref_px is not None
                and ref_px > 0.0
                and can_complete_before_end(
                    dec_ms,
                    hold_ms=min(hold_ms, max(0, term_cutoff - dec_ms)),
                    authorized_end_ms=view.authorized_end_ms,
                )
                and (dec_ms + 2 * HOUR_MS < term_cutoff)
            )

            if not has_pos:
                if can_enter and ref_px is not None:
                    t_u, init_r = self._compute_target_units(
                        sym, trig, ref_px, dec_ms, state.initial_capital_usdt
                    )
                    intents.append(
                        TargetOrderIntent(
                            intent_id=f"{self.config.policy_id}:{state.account_id}:ENT:{sym}:{dec_ms}",
                            group_id=f"{self.config.policy_id}:{dec_ms}",
                            symbol=sym,
                            target_units=t_u,
                            decision_ms=dec_ms,
                            release_ms=dec_ms,
                            reason=f"rv_breakout_{'long' if trig > 0 else 'short'}",
                            role="alpha",
                            sleeve=self.config.policy_id,
                            reference_price=ref_px,
                            initial_risk_usdt=init_r,
                        )
                    )
            else:
                assert pos is not None
                if trig == -cur_side and can_enter and ref_px is not None:
                    # Flip to opposite breakout direction
                    t_u, init_r = self._compute_target_units(
                        sym, trig, ref_px, dec_ms, state.initial_capital_usdt
                    )
                    intents.append(
                        TargetOrderIntent(
                            intent_id=f"{self.config.policy_id}:{state.account_id}:FLIP:{sym}:{dec_ms}",
                            group_id=f"{self.config.policy_id}:{dec_ms}",
                            symbol=sym,
                            target_units=t_u,
                            decision_ms=dec_ms,
                            release_ms=dec_ms,
                            reason=f"rv_breakout_flip_{'long' if trig > 0 else 'short'}",
                            role="alpha",
                            sleeve=self.config.policy_id,
                            reference_price=ref_px,
                            initial_risk_usdt=init_r,
                        )
                    )
                elif expired:
                    # Clean fixed-hold exit (ensures strict <= hold_hours age & exact sparse/dense parity)
                    intents.append(
                        TargetOrderIntent(
                            intent_id=f"{self.config.policy_id}:{state.account_id}:EXP:{sym}:{dec_ms}",
                            group_id=f"{self.config.policy_id}:{dec_ms}",
                            symbol=sym,
                            target_units=0.0,
                            decision_ms=dec_ms,
                            release_ms=dec_ms,
                            reason="fixed_hold_expiry",
                            role="alpha",
                            sleeve=self.config.policy_id,
                            cohort_id=pos.cohort_id,
                            reduction_fraction=1.0,
                            reference_price=ref_px,
                        )
                    )
        return intents


# =============================================================================
# SYS-A2: Majors Dual-Horizon Trend Consensus (14d & 30d) + Static Comparator
# =============================================================================


@dataclass(frozen=True, slots=True)
class MajorsTrendConsensusConfig:
    """Configuration for SYS-A2 (14d & 30d Trend Consensus with CASH Abstention & Deadband)."""

    policy_id: str = "SYS_A2_MAJORS_TREND_CONSENSUS_14_30"
    symbols: tuple[str, ...] = MAJORS_3
    short_days: int = 14
    long_days: int | None = 30  # None => single-horizon static TSMOM comparator!
    rebalance_hours: int = 24
    target_daily_vol_per_sym: float = 0.010
    max_leg_leverage: float = 0.80
    deadband_frac: float = 0.25
    use_vol_sizing: bool = True
    fixed_notional_weight: float = 0.30
    terminal_buffer_hours: int = 4

    def config_digest(self) -> str:
        return sha256_json(
            {
                "policy_id": self.policy_id,
                "symbols": list(self.symbols),
                "short_days": self.short_days,
                "long_days": self.long_days,
                "rebalance_hours": self.rebalance_hours,
                "target_daily_vol_per_sym": self.target_daily_vol_per_sym,
                "max_leg_leverage": self.max_leg_leverage,
                "deadband_frac": self.deadband_frac,
                "use_vol_sizing": self.use_vol_sizing,
                "fixed_notional_weight": self.fixed_notional_weight,
            }
        )


class MajorsTrendConsensusPolicy:
    """Runnable V2 policy for SYS-A2 & COMP-A static TSMOM comparator."""

    def __init__(self, panel_1h: pd.DataFrame, config: MajorsTrendConsensusConfig) -> None:
        self.config = config
        self._feat_by_sym = _compute_majors_features_from_panel(panel_1h, config.symbols)
        self._sig_by_sym: dict[str, dict[int, float]] = {}
        self._vol_by_sym: dict[str, dict[int, float]] = {}

        for sym in config.symbols:
            df = self._feat_by_sym[sym]
            cc = np.where(
                df["venue_tradable"].fillna(False).astype(bool)
                & df["bar_valid"].fillna(False).astype(bool)
                & (~df["hard_ceiling_vetoed"].fillna(False).astype(bool))
                & (df["close"] > 0),
                df["close"],
                np.nan,
            )
            log_c = pd.Series(np.log(cc), index=df.index)
            rs = log_c.diff(config.short_days * 24)
            if config.long_days is not None:
                rl = log_c.diff(config.long_days * 24)
                sig = 0.5 * (np.sign(rs) + np.sign(rl))  # +1, 0 (CASH!), or -1
            else:
                sig = np.sign(rs)

            dec_arr = df["decision_ms"].to_numpy(dtype="int64")
            vol_arr = df["daily_vol_7d"].to_numpy(dtype="float64")
            sig_arr = sig.fillna(0.0).to_numpy(dtype="float64")
            self._sig_by_sym[sym] = {
                int(d): float(s) for d, s in zip(dec_arr, sig_arr, strict=True)
            }
            self._vol_by_sym[sym] = {
                int(d): float(v) for d, v in zip(dec_arr, vol_arr, strict=True)
            }

    def decision_timestamps(
        self, start_ms: int, end_ms: int, *, prune_noops: bool = False
    ) -> list[int]:
        """Declared daily UTC 00:00 decision clock (unpruned by default for exact E/X deadband parity)."""
        step = int(self.config.rebalance_hours) * HOUR_MS
        first = ((int(start_ms) + step - 1) // step) * step
        term = int(end_ms) - int(self.config.terminal_buffer_hours) * HOUR_MS
        grid = list(range(first, term, step))
        if not prune_noops:
            ts_set = set(grid)
            ts_set.update(range(max(int(start_ms), term), int(end_ms), HOUR_MS))
            return sorted(ts_set)

        # Conservatively prune daily timestamps where NO symbol changes sign and NO symbol's
        # target units move by >= 0.5 * deadband_frac (keeps 100% exact parity on both E and X!).
        safe_db = 0.5 * float(self.config.deadband_frac)
        px_by_sym = {
            sym: {
                int(d): float(c)
                for d, c in zip(
                    self._feat_by_sym[sym]["decision_ms"].to_numpy(dtype="int64"),
                    self._feat_by_sym[sym]["close"].to_numpy(dtype="float64"),
                    strict=True,
                )
            }
            for sym in self.config.symbols
        }
        last_u: dict[str, float] = {sym: 0.0 for sym in self.config.symbols}
        kept: set[int] = set()
        for t in grid:
            fire = False
            next_u: dict[str, float] = {}
            for sym in self.config.symbols:
                s_val = self._sig_by_sym[sym].get(t, 0.0)
                px = px_by_sym[sym].get(t, 0.0)
                if abs(s_val) < 1e-6 or not math.isfinite(px) or px <= 0.0:
                    tu = 0.0
                else:
                    dv = self._vol_by_sym[sym].get(t, 0.03)
                    w = (
                        min(
                            self.config.max_leg_leverage,
                            self.config.target_daily_vol_per_sym / max(0.005, dv),
                        )
                        if self.config.use_vol_sizing
                        else self.config.fixed_notional_weight
                    )
                    tu = math.copysign(w / px, s_val)
                next_u[sym] = tu
                cu = last_u[sym]
                if (
                    (abs(cu) <= 1e-12) != (abs(tu) <= 1e-12)
                    or (cu * tu) < 0.0
                    or (abs(cu) > 1e-12 and abs(tu - cu) >= safe_db * abs(cu))
                ):
                    fire = True
            if fire:
                kept.add(t)
                for sym in self.config.symbols:
                    last_u[sym] = next_u[sym]
        kept.update(range(max(int(start_ms), term), int(end_ms), HOUR_MS))
        return sorted(kept)

    def decide(
        self,
        view: AsofMarketView,
        state: FilledAccountState,
        model_ref: ModelRef | None,
    ) -> list[TargetOrderIntent]:
        _ = model_ref
        dec_ms = int(view.decision_ms)
        term_cutoff = int(view.authorized_end_ms) - int(self.config.terminal_buffer_hours) * HOUR_MS
        intents: list[TargetOrderIntent] = []

        for sym in self.config.symbols:
            pos = state.positions.get(sym)
            cur_u = float(pos.signed_units) if pos is not None else 0.0
            ref_px = view.reference_prices.get(sym)

            if dec_ms >= term_cutoff:
                if abs(cur_u) > 1e-12 and pos is not None:
                    intents.append(
                        TargetOrderIntent(
                            intent_id=f"{self.config.policy_id}:{state.account_id}:TERM:{sym}:{dec_ms}",
                            group_id=f"TERM:{dec_ms}",
                            symbol=sym,
                            target_units=0.0,
                            decision_ms=dec_ms,
                            release_ms=dec_ms,
                            reason="terminal_flat",
                            role="terminal",
                            sleeve=self.config.policy_id,
                            cohort_id=pos.cohort_id,
                            reduction_fraction=1.0,
                            reference_price=ref_px,
                        )
                    )
                continue

            venue_ok = bool(view.venue_status.get(sym) and view.venue_status[sym].venue_tradable)
            s_val = self._sig_by_sym[sym].get(dec_ms, 0.0) if venue_ok else 0.0
            if (
                ref_px is None
                or ref_px <= 0.0
                or not can_complete_before_end(dec_ms, authorized_end_ms=view.authorized_end_ms)
            ):
                continue

            dv = self._vol_by_sym[sym].get(dec_ms, 0.03)
            if abs(s_val) < 1e-6:
                targ_u = 0.0
                init_r = None
            else:
                w = (
                    min(
                        self.config.max_leg_leverage,
                        self.config.target_daily_vol_per_sym / max(0.005, dv),
                    )
                    if self.config.use_vol_sizing
                    else self.config.fixed_notional_weight
                )
                notional = w * state.initial_capital_usdt
                targ_u = float(math.copysign(notional / ref_px, s_val))
                init_r = notional * dv

            # Apply deadband to avoid unnecessary fee churn on tiny vol adjustments
            if abs(cur_u) <= 1e-12 and abs(targ_u) <= 1e-12:
                continue
            same_sign = (cur_u * targ_u) > 0.0
            if same_sign and abs(targ_u - cur_u) <= self.config.deadband_frac * abs(cur_u):
                continue

            red_frac = None
            coh_id = None
            if abs(cur_u) > 1e-12 and pos is not None:
                if abs(targ_u) <= 1e-12:
                    red_frac = 1.0
                    coh_id = pos.cohort_id
                elif same_sign and abs(targ_u) < abs(cur_u):
                    red_frac = min(1.0, max(1e-6, (abs(cur_u) - abs(targ_u)) / abs(cur_u)))
                    coh_id = pos.cohort_id

            intents.append(
                TargetOrderIntent(
                    intent_id=f"{self.config.policy_id}:{state.account_id}:{sym}:{dec_ms}",
                    group_id=f"{self.config.policy_id}:{dec_ms}",
                    symbol=sym,
                    target_units=targ_u,
                    decision_ms=dec_ms,
                    release_ms=dec_ms,
                    reason="trend_consensus_rebalance"
                    if abs(targ_u) > 0
                    else "trend_disagree_cash",
                    role="alpha",
                    sleeve=self.config.policy_id,
                    cohort_id=coh_id,
                    reduction_fraction=red_frac,
                    reference_price=ref_px,
                    initial_risk_usdt=init_r if (abs(cur_u) <= 1e-12 or not same_sign) else None,
                )
            )
        return intents


# =============================================================================
# SYS-B1: Short Weak/High-Vol Alts (Squeeze-Filtered) + Consolidated Long BTC Hedge
# =============================================================================


@dataclass(frozen=True, slots=True)
class HedgedWeakAltShortConfig:
    """Configuration for SYS-B1 (and COMP-B1 static comparator / ablations)."""

    policy_id: str = "SYS_B1_HEDGED_WEAK_ALT_SHORT_BTC"
    rebalance_hours: int = 168
    phase_offset_hours: int = 0
    top_k: int = 3
    keep_rank_k: int | None = 6
    short_budget: float = 0.50
    hedge_mode: str = "btc_1to1"  # btc_1to1 | none
    use_inv_vol: bool = True
    weight_lowvol: float = 0.50
    weight_residmom: float = 0.50
    avoid_squeeze_prem_thresh: float | None = -0.0005
    max_alpha_hold_hours: int | None = 504  # None => unlimited, 504 => 21d alpha leg cap
    static_short_all_alts: bool = False  # True => COMP-B1 static comparator!
    hedge_deadband_frac: float = 0.15  # avoids micro-churn on pure BTC hedge
    terminal_buffer_hours: int = 4

    def config_digest(self) -> str:
        return sha256_json(
            {
                "policy_id": self.policy_id,
                "rebalance_hours": self.rebalance_hours,
                "phase_offset_hours": self.phase_offset_hours,
                "top_k": self.top_k,
                "keep_rank_k": self.keep_rank_k,
                "short_budget": self.short_budget,
                "hedge_mode": self.hedge_mode,
                "use_inv_vol": self.use_inv_vol,
                "weight_lowvol": self.weight_lowvol,
                "weight_residmom": self.weight_residmom,
                "avoid_squeeze_prem_thresh": self.avoid_squeeze_prem_thresh,
                "max_alpha_hold_hours": self.max_alpha_hold_hours,
                "static_short_all_alts": self.static_short_all_alts,
                "hedge_deadband_frac": self.hedge_deadband_frac,
            }
        )


class HedgedWeakAltShortPolicy:
    """Runnable V2 policy for SYS-B1: pure-PA + verified-basis weak-alt shorts hedged with BTC."""

    def __init__(self, panel_1h: pd.DataFrame, config: HedgedWeakAltShortConfig) -> None:
        self.config = config
        self.symbols = sorted(panel_1h["symbol"].unique().tolist())
        self.alt_symbols = [s for s in self.symbols if s not in MAJORS_3]
        self._grid_ms = np.sort(panel_1h["decision_ms"].unique()).astype("int64")
        self._ms_to_idx = {int(t): i for i, t in enumerate(self._grid_ms)}

        # Pivot clean closes, premium, tradability
        piv_c = panel_1h.pivot(index="decision_ms", columns="symbol", values="close").reindex(
            index=self._grid_ms, columns=self.symbols
        )
        piv_v = (
            panel_1h.pivot(index="decision_ms", columns="symbol", values="venue_tradable")
            .reindex(index=self._grid_ms, columns=self.symbols)
            .fillna(False)
            .astype(bool)
        )
        piv_b = (
            panel_1h.pivot(index="decision_ms", columns="symbol", values="bar_valid")
            .reindex(index=self._grid_ms, columns=self.symbols)
            .fillna(False)
            .astype(bool)
        )
        piv_h = (
            panel_1h.pivot(index="decision_ms", columns="symbol", values="hard_ceiling_vetoed")
            .reindex(index=self._grid_ms, columns=self.symbols)
            .fillna(False)
            .astype(bool)
        )
        piv_m = (
            panel_1h.pivot(index="decision_ms", columns="symbol", values="mark_ready")
            .reindex(index=self._grid_ms, columns=self.symbols)
            .fillna(False)
            .astype(bool)
        )
        piv_pr = panel_1h.pivot(index="decision_ms", columns="symbol", values="prem_mean").reindex(
            index=self._grid_ms, columns=self.symbols
        )

        trad = (
            piv_v.to_numpy(dtype=bool)
            & piv_b.to_numpy(dtype=bool)
            & (~piv_h.to_numpy(dtype=bool))
            & piv_m.to_numpy(dtype=bool)
            & (piv_c.to_numpy(dtype="float64") > 0.0)
        )
        cc = np.where(trad, piv_c.to_numpy(dtype="float64"), np.nan)
        df_c = pd.DataFrame(cc, columns=self.symbols)
        log_c = np.log(df_c)
        r1 = log_c.diff()

        vol_14d = (r1.rolling(336, min_periods=96).std() * math.sqrt(24.0)).to_numpy(
            dtype="float64"
        )
        vol_30d = (r1.rolling(720, min_periods=168).std() * math.sqrt(24.0)).to_numpy(
            dtype="float64"
        )
        self._vol_14d = np.where(np.isfinite(vol_14d) & (vol_14d > 0.005), vol_14d, 0.04)
        v30_safe = np.where(np.isfinite(vol_30d) & (vol_30d > 0.005), vol_30d, 0.04)

        btc_i = self.symbols.index("BTCUSDT")
        r1_btc = r1.iloc[:, btc_i]
        var_btc = r1_btc.rolling(720, min_periods=168).var().replace(0.0, np.nan)
        betas = np.ones_like(cc)
        for j in range(len(self.symbols)):
            if j != btc_i:
                betas[:, j] = (
                    (r1.iloc[:, j].rolling(720, min_periods=168).cov(r1_btc) / var_btc)
                    .clip(0.0, 3.0)
                    .fillna(1.0)
                    .to_numpy()
                )

        ret_14d = log_c.diff(336).to_numpy(dtype="float64")
        resid_14d = (ret_14d - betas * ret_14d[:, [btc_i]]) / v30_safe
        neg_log_vol14 = -np.log(np.where(np.isfinite(vol_14d) & (vol_14d > 0.005), vol_14d, np.nan))
        self._prem_24h = piv_pr.rolling(24, min_periods=12).mean().to_numpy(dtype="float64")
        self._trad = trad

        # Cross-sectional rank-normal scores in [-1, +1] at each timestamp
        t_len, n_sym = cc.shape
        score = np.full((t_len, n_sym), np.nan, dtype="float64")
        for t in range(t_len):
            ok_lv = trad[t] & np.isfinite(neg_log_vol14[t])
            ok_rm = trad[t] & np.isfinite(resid_14d[t])
            ok = ok_lv & ok_rm
            cnt = int(np.sum(ok))
            if cnt < 6:
                continue
            r_lv = np.empty(cnt, dtype="float64")
            r_lv[np.argsort(neg_log_vol14[t, ok], kind="mergesort")] = np.arange(
                cnt, dtype="float64"
            )
            r_lv = 2.0 * (r_lv / max(1.0, cnt - 1.0)) - 1.0

            r_rm = np.empty(cnt, dtype="float64")
            r_rm[np.argsort(resid_14d[t, ok], kind="mergesort")] = np.arange(cnt, dtype="float64")
            r_rm = 2.0 * (r_rm / max(1.0, cnt - 1.0)) - 1.0

            score[t, ok] = config.weight_lowvol * r_lv + config.weight_residmom * r_rm
        self._score = score

    def decision_timestamps(self, start_ms: int, end_ms: int) -> list[int]:
        """Weekly rebalance grid + exact pre-delisting / terminal flat checks."""
        step = int(self.config.rebalance_hours) * HOUR_MS
        off = int(self.config.phase_offset_hours) * HOUR_MS
        first = ((int(start_ms) - off + step - 1) // step) * step + off
        term = int(end_ms) - int(self.config.terminal_buffer_hours) * HOUR_MS
        ts_set = set(range(first, term, step))
        ts_set.update(range(max(int(start_ms), term), int(end_ms), HOUR_MS))
        # Also include exact 4h boundaries around known venue tradability drops (causal PIT watch!)
        # For any bar where trad[t, j] transitions True -> False, check at t to unwind lawfully if possible.
        for j in range(len(self.symbols)):
            col = self._trad[:, j]
            drops = np.flatnonzero(col[:-1] & (~col[1:])) + 1
            for idx in drops:
                t_d = int(self._grid_ms[idx])
                if int(start_ms) <= t_d < term:
                    ts_set.add(t_d)
        return sorted(ts_set)

    def decide(
        self,
        view: AsofMarketView,
        state: FilledAccountState,
        model_ref: ModelRef | None,
    ) -> list[TargetOrderIntent]:
        _ = model_ref
        dec_ms = int(view.decision_ms)
        term_cutoff = int(view.authorized_end_ms) - int(self.config.terminal_buffer_hours) * HOUR_MS
        intents: list[TargetOrderIntent] = []

        # Terminal flat before authorized_end_ms
        if dec_ms >= term_cutoff:
            for sym, pos in sorted(state.positions.items()):
                if abs(pos.signed_units) <= 1e-12:
                    continue
                intents.append(
                    TargetOrderIntent(
                        intent_id=f"{self.config.policy_id}:{state.account_id}:TERM:{sym}:{dec_ms}",
                        group_id=f"TERM:{dec_ms}",
                        symbol=sym,
                        target_units=0.0,
                        decision_ms=dec_ms,
                        release_ms=dec_ms,
                        reason="terminal_flat",
                        role="terminal",
                        sleeve=self.config.policy_id,
                        cohort_id=pos.cohort_id,
                        reduction_fraction=1.0,
                        reference_price=view.reference_prices.get(sym),
                    )
                )
            return intents

        t_idx = self._ms_to_idx.get(dec_ms)
        if t_idx is None:
            return []

        step = int(self.config.rebalance_hours) * HOUR_MS
        off = int(self.config.phase_offset_hours) * HOUR_MS
        is_reb = ((dec_ms - off) % step) == 0

        # Non-rebalance safety check: only exit held symbols that lost venue tradability
        if not is_reb:
            for sym, pos in sorted(state.positions.items()):
                if abs(pos.signed_units) <= 1e-12:
                    continue
                vsnap = view.venue_status.get(sym)
                if vsnap is not None and not vsnap.venue_tradable:
                    intents.append(
                        TargetOrderIntent(
                            intent_id=f"{self.config.policy_id}:{state.account_id}:PITFLAT:{sym}:{dec_ms}",
                            group_id=f"PITFLAT:{dec_ms}",
                            symbol=sym,
                            target_units=0.0,
                            decision_ms=dec_ms,
                            release_ms=dec_ms,
                            reason=f"pit_untradable:{vsnap.reason}",
                            role="safety",
                            sleeve=self.config.policy_id,
                            cohort_id=pos.cohort_id,
                            reduction_fraction=1.0,
                            reference_price=view.reference_prices.get(sym),
                        )
                    )
            return intents

        # Weekly rebalance decision
        btc_ok = (
            bool(view.venue_status.get("BTCUSDT") and view.venue_status["BTCUSDT"].venue_tradable)
            and view.reference_prices.get("BTCUSDT") is not None
            and float(view.reference_prices["BTCUSDT"]) > 0.0
        )
        if self.config.hedge_mode == "btc_1to1" and not btc_ok:
            return []

        # Collect eligible altcoins strictly causally at dec_ms
        max_hold_ms = (
            int(self.config.max_alpha_hold_hours) * HOUR_MS
            if self.config.max_alpha_hold_hours is not None
            else None
        )
        eligible: list[tuple[float, str, int]] = []
        for sym in self.alt_symbols:
            j = self.symbols.index(sym)
            vsnap = view.venue_status.get(sym)
            ref_px = view.reference_prices.get(sym)
            if not (vsnap and vsnap.venue_tradable and ref_px is not None and ref_px > 0.0):
                continue
            if not bool(self._trad[t_idx, j]):
                continue
            # Check max alpha continuous hold cap on currently held shorts (forces 1-cycle rotation!)
            pos = state.positions.get(sym)
            if (
                max_hold_ms is not None
                and pos is not None
                and abs(pos.signed_units) > 1e-12
                and int(pos.exposure_age_ms) >= max_hold_ms - FIVE_MIN_MS
            ):
                continue
            if self.config.static_short_all_alts:
                eligible.append((0.0, sym, j))
            else:
                sc_v = float(self._score[t_idx, j])
                if not np.isfinite(sc_v):
                    continue
                if self.config.avoid_squeeze_prem_thresh is not None:
                    pr_v = float(self._prem_24h[t_idx, j])
                    if not (np.isfinite(pr_v) and pr_v >= self.config.avoid_squeeze_prem_thresh):
                        continue
                eligible.append((sc_v, sym, j))

        eligible.sort(key=lambda x: (x[0], x[1]))
        target_weights: dict[str, float] = {}
        if self.config.static_short_all_alts:
            if len(eligible) >= 4:
                for _, sym, _ in eligible:
                    target_weights[sym] = -self.config.short_budget / len(eligible)
        else:
            k = int(self.config.top_k)
            if len(eligible) >= max(4, k + 1):
                chosen: list[tuple[str, int]] = []
                if self.config.keep_rank_k is not None and self.config.keep_rank_k > k:
                    keep_syms = {sym for _, sym, _ in eligible[: self.config.keep_rank_k]}
                    for sym in sorted(state.positions.keys()):
                        pos = state.positions[sym]
                        if sym in keep_syms and pos.signed_units < -1e-12 and len(chosen) < k:
                            chosen.append((sym, self.symbols.index(sym)))
                for _, sym, j in eligible:
                    if all(c[0] != sym for c in chosen) and len(chosen) < k:
                        chosen.append((sym, j))

                if self.config.use_inv_vol:
                    inv_v = np.array(
                        [1.0 / max(0.01, float(self._vol_14d[t_idx, j])) for _, j in chosen]
                    )
                    inv_v = inv_v / float(np.sum(inv_v))
                    for (sym, _), wt in zip(chosen, inv_v, strict=True):
                        target_weights[sym] = -float(self.config.short_budget * wt)
                else:
                    for sym, _ in chosen:
                        target_weights[sym] = -float(self.config.short_budget / len(chosen))

        # Hedge leg: pure BTC 1:1 matching total short budget (continuous exposure, no fake close/reopen!)
        short_gross_w = float(sum(-w for w in target_weights.values()))
        if self.config.hedge_mode == "btc_1to1" and short_gross_w > 1e-6:
            target_weights["BTCUSDT"] = short_gross_w

        # Emit TargetOrderIntents ONLY for symbols whose target changes meaningfully (no phantom churn!)
        all_syms = sorted(set(target_weights.keys()) | set(state.positions.keys()))
        cap = float(state.initial_capital_usdt)
        gid = f"{self.config.policy_id}:{dec_ms}"

        for sym in all_syms:
            pos = state.positions.get(sym)
            cur_u = float(pos.signed_units) if pos is not None else 0.0
            ref_px = view.reference_prices.get(sym)
            if ref_px is None or ref_px <= 0.0:
                continue
            tw = target_weights.get(sym, 0.0)
            targ_u = (tw * cap) / ref_px if abs(tw) > 1e-12 else 0.0

            if abs(cur_u) <= 1e-12 and abs(targ_u) <= 1e-12:
                continue
            # Keep held alpha short without resize churn if staying on same side within 20%,
            # and keep BTC hedge within hedge_deadband_frac to avoid unnecessary turnover!
            same_sign = (cur_u * targ_u) > 0.0
            db = self.config.hedge_deadband_frac if sym == "BTCUSDT" else 0.20
            if same_sign and abs(targ_u - cur_u) <= db * abs(cur_u):
                continue

            j = self.symbols.index(sym)
            dv = float(self._vol_14d[t_idx, j])
            is_hedge = sym == "BTCUSDT" and self.config.hedge_mode == "btc_1to1"
            red_frac = None
            coh_id = None
            if abs(cur_u) > 1e-12 and pos is not None:
                if abs(targ_u) <= 1e-12:
                    red_frac = 1.0
                    coh_id = pos.cohort_id
                elif same_sign and abs(targ_u) < abs(cur_u):
                    red_frac = min(1.0, max(1e-6, (abs(cur_u) - abs(targ_u)) / abs(cur_u)))
                    coh_id = pos.cohort_id

            init_r = (abs(tw) * cap * dv) if (abs(cur_u) <= 1e-12 and abs(targ_u) > 1e-12) else None
            intents.append(
                TargetOrderIntent(
                    intent_id=f"{self.config.policy_id}:{state.account_id}:{sym}:{dec_ms}",
                    group_id=gid,
                    symbol=sym,
                    target_units=targ_u,
                    decision_ms=dec_ms,
                    release_ms=dec_ms,
                    reason="btc_hedge_refresh"
                    if is_hedge
                    else ("weak_alt_short" if targ_u < 0 else "rotate_flat"),
                    role="hedge" if is_hedge else "alpha",
                    sleeve=self.config.policy_id,
                    cohort_id=coh_id,
                    reduction_fraction=red_frac,
                    reference_price=ref_px,
                    initial_risk_usdt=init_r,
                    priority=10.0 if is_hedge else 5.0,
                )
            )
        return intents


# =============================================================================
# Rolling Walk-Forward Vintage Adapter (Validates ModelRef at Every Decision!)
# =============================================================================


@dataclass(frozen=True, slots=True)
class VintageSpec:
    """One causally purged rolling model vintage with its bound parameters and ModelRef."""

    model_ref: ModelRef
    selected_symbols: tuple[str, ...]
    train_start_ms: int
    train_end_ms: int
    scores_by_symbol: dict[str, float]


class RollingVintageT11Adapter:
    """Thin policy adapter implementing R2 rolling ModelRef vintage selection & validation.

    - Selects the active vintage strictly using view.decision_ms (latest vintage with
      valid_from_ms <= view.decision_ms).
    - Explicitly unpacks `ok, reasons = active_ref.validate_at_decision(view.decision_ms)`
      on every decision.
    - Binds selected symbols to active_ref.model_digest.
    - Without a valid vintage, blocks ALL new risk-increasing entries while preserving
      lawful exits and safety!
    """

    def __init__(
        self,
        base_policy: MajorsRVBreakoutPolicy,
        vintages: Sequence[VintageSpec],
    ) -> None:
        self.base_policy = base_policy
        self.vintages = tuple(sorted(vintages, key=lambda v: v.model_ref.valid_from_ms))
        self.validation_log: list[dict[str, Any]] = []

    def select_active_vintage(self, decision_ms: int) -> VintageSpec | None:
        cands = [v for v in self.vintages if v.model_ref.valid_from_ms <= int(decision_ms)]
        return cands[-1] if cands else None

    def allowed_symbols_at(self, decision_ms: int) -> set[str]:
        """Pure causal helper returning allowed entry symbols at decision_ms (for reachable-state schedule)."""
        dec_ms = int(decision_ms)
        vintage = self.select_active_vintage(dec_ms)
        if vintage is None:
            return set()
        active_ref = vintage.model_ref
        ok, _ = active_ref.validate_at_decision(dec_ms)
        expected_digest = sha256_json(
            {
                "selected_symbols": list(vintage.selected_symbols),
                "train_start_ms": vintage.train_start_ms,
                "train_end_ms": vintage.train_end_ms,
            }
        )
        if not ok or active_ref.model_digest != expected_digest:
            return set()
        return set(vintage.selected_symbols)

    def decide(
        self,
        view: AsofMarketView,
        state: FilledAccountState,
        model_ref: ModelRef | None,
    ) -> list[TargetOrderIntent]:
        _ = model_ref
        dec_ms = int(view.decision_ms)
        vintage = self.select_active_vintage(dec_ms)
        if vintage is None:
            # No valid vintage yet: block ALL new entries, allow only exits/terminal flats!
            raw = self.base_policy.decide(view, state, None, allowed_symbols=set())
            return [it for it in raw if abs(it.target_units) <= 1e-12]

        active_ref = vintage.model_ref
        ok, reasons = active_ref.validate_at_decision(dec_ms)
        # Verify parameter digest binding
        expected_digest = sha256_json(
            {
                "selected_symbols": list(vintage.selected_symbols),
                "train_start_ms": vintage.train_start_ms,
                "train_end_ms": vintage.train_end_ms,
            }
        )
        if active_ref.model_digest != expected_digest:
            ok = False
            reasons = (*reasons, "model_digest_mismatch")

        self.validation_log.append(
            {
                "decision_ms": dec_ms,
                "account_id": state.account_id,
                "model_id": active_ref.model_id,
                "model_version": active_ref.model_version,
                "valid": ok,
                "reasons": list(reasons),
                "selected_symbols": list(vintage.selected_symbols),
            }
        )
        if not ok:
            # Block new model risk while preserving safety & lawful exits
            raw = self.base_policy.decide(view, state, None, allowed_symbols=set())
            return [it for it in raw if abs(it.target_units) <= 1e-12]

        return self.base_policy.decide(
            view, state, active_ref, allowed_symbols=set(vintage.selected_symbols)
        )


def _run_hold_state_machine(trig: np.ndarray, hold_h: int) -> np.ndarray:
    """Convert trigger matrix (T, N) in {-1, 0, +1} into fixed-hold + flip state (T, N)."""
    t_len, n_sym = trig.shape
    out = np.zeros((t_len, n_sym), dtype="float64")
    for j in range(n_sym):
        pos = 0
        exp = -1
        for t in range(t_len):
            tr = int(trig[t, j])
            if pos != 0 and t >= exp:
                pos = 0
            if pos == 0:
                if tr != 0:
                    pos = tr
                    exp = t + hold_h
            elif tr == -pos:
                pos = tr
                exp = t + hold_h
            out[t, j] = float(pos)
    return out


def build_purged_t11_coin_vintages(
    panel_1h: pd.DataFrame,
    base_cfg: MajorsRVBreakoutConfig,
    *,
    wf_start_ms: int,
    wf_end_ms: int,
    refit_days: int = 90,
    top_k_coins: int = 2,
    expiry_days: int = 120,
) -> list[VintageSpec]:
    """Fit quarterly purged rolling coin-selection vintages strictly on prior mature episodes."""

    feats = _compute_majors_features_from_panel(panel_1h, base_cfg.symbols)
    hold_h = int(base_cfg.hold_hours)
    purge_ms = (hold_h + 1) * HOUR_MS  # full hold horizon + 1h execution/avail purge!

    # Precompute per-symbol causal realized hourly return of T11 (strictly matured at bar close!)
    sym_hourly: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    for sym in base_cfg.symbols:
        df = feats[sym]
        q_ok = (df["rv12_pmin48"] < base_cfg.quiet_thresh) | (
            df["gk12_pmin48"] < base_cfg.quiet_thresh
        )
        e_ok = (df["rv_term_12"] > base_cfg.rv_expand_thresh) & (
            df["gk_term_12"] > base_cfg.gk_expand_thresh
        )
        lm = (
            q_ok
            & e_ok
            & (df["er12"] >= base_cfg.er_min)
            & (df["clv12"] >= base_cfg.clv_min)
            & (df["ret12"] > 0.0)
        )
        sm = (
            q_ok
            & e_ok
            & (df["er12"] >= base_cfg.er_min)
            & (df["clv12"] <= -base_cfg.clv_min)
            & (df["ret12"] < 0.0)
        )
        trig = np.where(lm.fillna(False), 1, np.where(sm.fillna(False), -1, 0)).reshape(-1, 1)
        st = _run_hold_state_machine(trig, hold_h)[:, 0]
        c = df["close"].to_numpy(dtype="float64")
        dv = df["daily_vol_7d"].to_numpy(dtype="float64")
        fr = df["funding_rate_hour"].fillna(0.0).to_numpy(dtype="float64")
        w = st * np.minimum(
            base_cfg.max_leg_leverage, base_cfg.target_daily_vol_per_sym / np.maximum(0.005, dv)
        )
        r1 = np.zeros(len(c), dtype="float64")
        r1[1:] = c[1:] / np.maximum(c[:-1], EPS) - 1.0
        # Bar t return earned by weight decided at t-1, minus funding and 10bp/s turnover
        dw = np.zeros(len(w), dtype="float64")
        dw[1:] = np.abs(w[1:] - w[:-1])
        ret_h = np.zeros(len(c), dtype="float64")
        ret_h[1:] = w[:-1] * (r1[1:] - fr[1:]) - 0.0010 * dw[1:]
        sym_hourly[sym] = (df["decision_ms"].to_numpy(dtype="int64"), ret_h)

    vintages: list[VintageSpec] = []
    v_idx = 0
    t_origin = int(wf_start_ms)
    while t_origin < int(wf_end_ms) and t_origin < DEV_CUTOFF_MS:
        fit_cutoff_ms = t_origin - HOUR_MS
        max_lbl_end = fit_cutoff_ms - purge_ms
        scores: dict[str, float] = {}
        for sym in base_cfg.symbols:
            d_arr, r_arr = sym_hourly[sym]
            m = (d_arr >= 1640995200000) & (d_arr <= max_lbl_end)
            sub = r_arr[m]
            if len(sub) >= 240 and np.std(sub, ddof=1) > 1e-12:
                scores[sym] = float(np.mean(sub) / np.std(sub, ddof=1) * math.sqrt(8760.0))
            else:
                scores[sym] = 0.0
        ranked = sorted(base_cfg.symbols, key=lambda s: (-scores[s], s))
        selected = tuple(sorted(ranked[:top_k_coins]))
        v_idx += 1
        digest = sha256_json(
            {
                "selected_symbols": list(selected),
                "train_start_ms": 1640995200000,
                "train_end_ms": int(max_lbl_end),
            }
        )
        mref = ModelRef(
            model_id="T11_WF_COIN_SELECTOR",
            model_version=f"v{v_idx:02d}",
            fit_cutoff_ms=fit_cutoff_ms,
            fit_completed_ms=fit_cutoff_ms + 60_000,  # simulated 60s fit latency
            valid_from_ms=t_origin,
            max_label_end_ms=max_lbl_end,
            max_label_available_ms=max_lbl_end,
            max_training_input_available_ms=max_lbl_end,
            model_digest=digest,
            expires_at_ms=min(DEV_CUTOFF_MS - 1, t_origin + expiry_days * DAY_MS),
        )
        vintages.append(
            VintageSpec(
                model_ref=mref,
                selected_symbols=selected,
                train_start_ms=1640995200000,
                train_end_ms=int(max_lbl_end),
                scores_by_symbol=scores,
            )
        )
        t_origin += int(refit_days) * DAY_MS
    return vintages


from .batch1_abc import BATCH1_ABC_CATALOG, build_batch1_policy
from .swarm_r1 import SWARM_R1_CATALOG, build_swarm_r1_policy
from .swarm_r2 import SWARM_R2_CATALOG, build_swarm_r2_policy
from .swarm_r2b import SWARM_R2B_CATALOG, build_swarm_r2b_policy

PACK2_CATALOG = ("SYS-A1", "SYS-A2", "SYS-B1", "COMP-A", "COMP-B1", "SYS-A1-WF")
CATALOG = (
    *PACK2_CATALOG,
    *BATCH1_ABC_CATALOG,
    *SWARM_R1_CATALOG,
    *SWARM_R2_CATALOG,
    *SWARM_R2B_CATALOG,
)


def reference(name, panel, window, capital, params=None, *, symbols=None):
    """Frozen PACK-2 clocks + Batch 1 ABC Tier 1 + Swarm R1/R2/R2B policies."""
    opts = (
        params
        if (name in SWARM_R1_CATALOG or name in SWARM_R2_CATALOG or name in SWARM_R2B_CATALOG)
        else dict(params or {})
    )
    if name not in CATALOG:
        raise ValueError(name)
    if name in BATCH1_ABC_CATALOG:
        policy = build_batch1_policy(name, panel, opts, start_ms=window[0])
        return {
            "decide": policy.decide,
            "safety_decide": make_terminal_safety_decide(terminal_buffer_ms=2 * HOUR_MS),
            "decision_timestamps_ms": policy.decision_timestamps(*window),
        }
    if name in SWARM_R1_CATALOG:
        policy = build_swarm_r1_policy(name, panel, opts, start_ms=window[0], symbols=symbols)
        return {
            "decide": policy.decide,
            "safety_decide": make_terminal_safety_decide(terminal_buffer_ms=2 * HOUR_MS),
            "decision_timestamps_ms": policy.decision_timestamps(*window),
        }
    if name in SWARM_R2_CATALOG:
        policy = build_swarm_r2_policy(name, panel, opts, start_ms=window[0], symbols=symbols)
        return {
            "decide": policy.decide,
            "safety_decide": make_terminal_safety_decide(terminal_buffer_ms=2 * HOUR_MS),
            "decision_timestamps_ms": policy.decision_timestamps(*window),
        }
    if name in SWARM_R2B_CATALOG:
        policy = build_swarm_r2b_policy(name, panel, opts, start_ms=window[0], symbols=symbols)
        return {
            "decide": policy.decide,
            "safety_decide": make_terminal_safety_decide(terminal_buffer_ms=2 * HOUR_MS),
            "decision_timestamps_ms": policy.decision_timestamps(*window),
        }
    if name in ("SYS-A1", "SYS-A1-WF"):
        cfg = MajorsRVBreakoutConfig(**opts)
        base = MajorsRVBreakoutPolicy(panel, cfg)
        policy = base
        allowed = None
        if name == "SYS-A1-WF":
            vintage = build_purged_t11_coin_vintages(
                panel, cfg, wf_start_ms=window[0], wf_end_ms=window[1]
            )
            policy = RollingVintageT11Adapter(base, vintage)
            allowed = policy.allowed_symbols_at
        times = base.candidate_decision_timestamps(
            *window, min_capital_usdt=capital, allowed_symbols_fn=allowed
        )
    elif name in ("SYS-A2", "COMP-A"):
        if name == "COMP-A":
            opts.update(policy_id="COMP_A_STATIC_TSMOM_14D_3MAJ", long_days=None)
        policy = MajorsTrendConsensusPolicy(panel, MajorsTrendConsensusConfig(**opts))
        times = policy.decision_timestamps(*window, prune_noops=False)
    else:
        if name == "COMP-B1":
            opts.update(
                policy_id="COMP_B1_STATIC_SHORT_ALL_ALTS_BTC",
                static_short_all_alts=True,
                max_alpha_hold_hours=None,
            )
        policy = HedgedWeakAltShortPolicy(panel, HedgedWeakAltShortConfig(**opts))
        times = policy.decision_timestamps(*window)
    return {
        "decide": policy.decide,
        "safety_decide": make_terminal_safety_decide(terminal_buffer_ms=2 * HOUR_MS),
        "decision_timestamps_ms": times,
    }
