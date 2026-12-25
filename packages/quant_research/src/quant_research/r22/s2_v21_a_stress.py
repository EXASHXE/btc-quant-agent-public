"""STRESS-S3: 16-Path Stress Matrix & Native Decimal lifecycle.py Parity on Converged Sleeve A Finalists.

Implements the complete 16-path stress matrix (strictly DEV < 2026-05-01 UTC):
  1. Cost ladder (4 paths):
       - P01_COST_BASE_6_5BP  (6.5 bp/side BASE_PROXY)
       - P02_COST_ADV_10BP    (10.0 bp/side ADVERSE_PROXY)
       - P03_COST_STRESS_12BP (12.0 bp/side: 5 bp fee + 2 bp half-spread + 5 bp slip)
       - P04_COST_STRESS_15BP (15.0 bp/side: 5 bp fee + 3 bp half-spread + 7 bp slip)
  2. Execution latency / fill delay (2 paths at ADVERSE_PROXY):
       - P05_LATENCY_ENTRY_PLUS_5M (+1 extra 5m bar entry delay)
       - P06_LATENCY_EXIT_PLUS_5M  (+1 extra 5m bar exit delay, hard stop stays live)
  3. Stop slippage / adverse gap shock (2 paths at ADVERSE_PROXY):
       - P07_STOP_SLIP_PLUS_25BP (+25 bp extra protective stop slippage)
       - P08_STOP_SLIP_PLUS_50BP (+50 bp extra protective stop slippage)
  4. Capacity stress (2 paths at ADVERSE_PROXY):
       - P09_CAPACITY_5PCT   (5.0% prior-bar capacity = 0.5x liquidity)
       - P10_CAPACITY_2_5PCT (2.5% prior-bar capacity = 0.25x liquidity)
  5. Funding shock (2 paths at ADVERSE_PROXY):
       - P11_FUNDING_1_5X (1.5x funding rate magnitude)
       - P12_FUNDING_2_0X (2.0x funding rate magnitude)
  6. Calendar / regime robustness (4 paths at ADVERSE_PROXY):
       - P13_ROBUST_LBWO_7D         (leave-best-7D-block-out)
       - P14_ROBUST_LB28DO_28D      (leave-best-28D-block-out)
       - P15_ROBUST_LBYO            (leave-best-year-out)
       - P16_ROBUST_SINGLE_ASSET_DROP (ex-BTC, ex-ETH, ex-SOL sub-table + worst-asset-drop)

All execution paths conserve exact Decimal cash/quantity and are verified against native
``lifecycle.replay`` across >= 40 distinct stratified episodes with 0 decision flips.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from heapq import heappop, heappush
from typing import Any, Literal

import numpy as np

from .._common import ZERO, D, ResearchError, exact
from ..records import LookaheadError
from . import lifecycle as life
from .replay_adapter import ADVERSE_PROXY_COST, BASE_PROXY_COST, ExecutionCostSpec
from .s2_v15_exec_contracts import (
    DEV_CUTOFF_MS,
    MS_1H,
    MS_4H,
    MS_5M,
    OOS_START_MS,
    EpisodeResult,
    V15AssetPath,
    make_v15_path,
)
from .s2_v15_exec_kernel import L3Signal, _EpisodeSettled
from .s2_v15_exec_tape import Tape5m, to_dec
from .s2_v15_short72_contracts import (
    ASSETS,
    OOS_72H_FULL_DAY_END_EXCL_MS,
    PURGE_72H_MS,
    SHORT72_CONFIG,
    ExtendedExitPolicySpec,
)
from .s2_v15_short72_exec import _X3ProtEpisodeManager, assert_short72_episode_parity
from .s2_v20_port_engine import (
    CLOSE,
    FUND,
    HIGH,
    INITIAL,
    LOW,
    OPEN,
    PHASES,
    PortfolioResult,
    Trade,
    _postings,
    prepare,
)
from .s2_v20_port_risk import FLOOR, TIERS, Exposure, allocate_batch
from .s2_v20_port_study import _key
from .s2_v21_a_ml_hold import (
    ML2_CHECKPOINT_HOURS,
    ML2_FEATURE_NAMES,
    DeltaVModel,
    FoldModelSchedule,
)
from .s2_v21_a_path_diag import BarSnapshot, Flow5m, compute_checkpoint_features
from .s2_v21_a_port import (
    VARIANT_BY_NAME,
    SurvivalVariant,
    _compute_4h_marked_exposure,
    score_v21,
    variant_signals_v21,
)

_ONE = D("1")
_HALF = D("0.5")
_BPS = D("10000")

STRESS_12_COST = ExecutionCostSpec(
    name="STRESS_12",
    taker_fee_bps=D("5.0"),
    half_spread_bps=D("2.0"),
    slippage_bps=D("5.0"),
    forced_gap_bps=D("40.0"),
)

STRESS_15_COST = ExecutionCostSpec(
    name="STRESS_15",
    taker_fee_bps=D("5.0"),
    half_spread_bps=D("3.0"),
    slippage_bps=D("7.0"),
    forced_gap_bps=D("40.0"),
)

STRESS_BASE_FINALISTS: tuple[str, ...] = (
    "PORT_MOD_175+BATCH",
    "PORT_MOD_175+BATCH+SOL_SUB",
    "PORT_AGG_75+BATCH",
)

StressCategory = Literal[
    "COST_LADDER",
    "EXEC_LATENCY",
    "STOP_SLIPPAGE",
    "CAPACITY",
    "FUNDING_SHOCK",
    "CALENDAR_ROBUSTNESS",
]


@dataclass(frozen=True)
class StressPathSpec:
    path_id: str
    category: StressCategory
    description: str
    cost: ExecutionCostSpec = ADVERSE_PROXY_COST
    entry_delay_bars: int = 0
    exit_delay_bars: int = 0
    stop_slip_bps: Decimal = ZERO
    capacity_fraction: Decimal = SHORT72_CONFIG.capacity_fraction
    funding_mult: float = 1.0
    robustness_kind: str | None = None  # None | "LBWO" | "LB28DO" | "LBYO" | "SINGLE_ASSET_DROP"


STRESS_16_PATHS: tuple[StressPathSpec, ...] = (
    # 1. Cost ladder (4 paths)
    StressPathSpec(
        "P01_COST_BASE_6_5BP", "COST_LADDER", "6.5 bp/side (BASE_PROXY)", cost=BASE_PROXY_COST
    ),
    StressPathSpec(
        "P02_COST_ADV_10BP", "COST_LADDER", "10.0 bp/side (ADVERSE_PROXY)", cost=ADVERSE_PROXY_COST
    ),
    StressPathSpec(
        "P03_COST_STRESS_12BP", "COST_LADDER", "12.0 bp/side (STRESS_12)", cost=STRESS_12_COST
    ),
    StressPathSpec(
        "P04_COST_STRESS_15BP", "COST_LADDER", "15.0 bp/side (STRESS_15)", cost=STRESS_15_COST
    ),
    # 2. Execution latency / fill delay (2 paths at ADV)
    StressPathSpec(
        "P05_LATENCY_ENTRY_PLUS_5M",
        "EXEC_LATENCY",
        "+1 extra 5m bar entry delay (ADV)",
        entry_delay_bars=1,
    ),
    StressPathSpec(
        "P06_LATENCY_EXIT_PLUS_5M",
        "EXEC_LATENCY",
        "+1 extra 5m bar exit delay (ADV)",
        exit_delay_bars=1,
    ),
    # 3. Stop slippage / adverse gap shock (2 paths at ADV)
    StressPathSpec(
        "P07_STOP_SLIP_PLUS_25BP",
        "STOP_SLIPPAGE",
        "+25 bp extra protective stop slippage (ADV)",
        stop_slip_bps=D("25"),
    ),
    StressPathSpec(
        "P08_STOP_SLIP_PLUS_50BP",
        "STOP_SLIPPAGE",
        "+50 bp extra protective stop slippage (ADV)",
        stop_slip_bps=D("50"),
    ),
    # 4. Capacity stress (2 paths at ADV)
    StressPathSpec(
        "P09_CAPACITY_5PCT",
        "CAPACITY",
        "5.0% prior-bar capacity (0.5x liquidity, ADV)",
        capacity_fraction=D("0.05"),
    ),
    StressPathSpec(
        "P10_CAPACITY_2_5PCT",
        "CAPACITY",
        "2.5% prior-bar capacity (0.25x liquidity, ADV)",
        capacity_fraction=D("0.025"),
    ),
    # 5. Funding shock (2 paths at ADV)
    StressPathSpec(
        "P11_FUNDING_1_5X",
        "FUNDING_SHOCK",
        "1.5x funding magnitude (ADV)",
        funding_mult=1.5,
    ),
    StressPathSpec(
        "P12_FUNDING_2_0X",
        "FUNDING_SHOCK",
        "2.0x funding magnitude (ADV)",
        funding_mult=2.0,
    ),
    # 6. Calendar / regime robustness (4 paths at ADV)
    StressPathSpec(
        "P13_ROBUST_LBWO_7D",
        "CALENDAR_ROBUSTNESS",
        "Leave-best-7D-block-out (LBWO, ADV)",
        robustness_kind="LBWO",
    ),
    StressPathSpec(
        "P14_ROBUST_LB28DO_28D",
        "CALENDAR_ROBUSTNESS",
        "Leave-best-28D-block-out (LB28DO, ADV)",
        robustness_kind="LB28DO",
    ),
    StressPathSpec(
        "P15_ROBUST_LBYO",
        "CALENDAR_ROBUSTNESS",
        "Leave-best-year-out (LBYO, ADV)",
        robustness_kind="LBYO",
    ),
    StressPathSpec(
        "P16_ROBUST_SINGLE_ASSET_DROP",
        "CALENDAR_ROBUSTNESS",
        "Worst single-asset drop among ex-BTC/ex-ETH/ex-SOL (ADV)",
        robustness_kind="SINGLE_ASSET_DROP",
    ),
)

STRESS_PATH_BY_ID: dict[str, StressPathSpec] = {p.path_id: p for p in STRESS_16_PATHS}


@exact
def shock_protective_price(
    raw_px: Decimal, side_pos: int, stop_slip_bps: Decimal, tick: Decimal
) -> Decimal:
    """Apply conservative tick-aligned adverse gap shock to a triggered protective probe price."""
    if stop_slip_bps <= ZERO:
        return raw_px
    frac = stop_slip_bps / _BPS
    if side_pos == 1:
        # Long protective stop fills LOWER -> floor to tick (strictly <= raw_px)
        shocked = raw_px * (_ONE - frac)
        ticks = (shocked / tick).to_integral_value(rounding=ROUND_FLOOR)
        return max(tick, ticks * tick)
    # Short protective stop fills HIGHER -> ceil to tick (strictly >= raw_px)
    shocked = raw_px * (_ONE + frac)
    ticks = (shocked / tick).to_integral_value(rounding=ROUND_CEILING)
    return ticks * tick


def make_funding_shocked_tapes(tapes: dict[str, Tape5m], mult: float) -> dict[str, Tape5m]:
    """Return read-only Tape5m views with funding rates scaled by ``mult``."""
    if mult == 1.0:
        return tapes
    out: dict[str, Tape5m] = {}
    for a, tape in tapes.items():
        if tape.last_close_ms >= DEV_CUTOFF_MS:
            raise LookaheadError(f"Tape {a} reaches Holdout cutoff")
        out[a] = replace(tape, f_rate=tape.f_rate * float(mult))
    return out


# ---------------------------------------------------------------------------
# Native lifecycle.py Stress Episode Manager (Latency + Protective Stop Slippage)
# ---------------------------------------------------------------------------


@dataclass
class _StressEpisodeManager(_X3ProtEpisodeManager):
    """Native lifecycle.py episode manager supporting +entry_delay_bars, +exit_delay_bars, and optional ML-2."""

    entry_delay_bars: int = 0
    exit_delay_bars: int = 0
    current_mark_px: Decimal = ZERO
    delayed_exit_submit_ms: int | None = None
    delayed_exit_reason: str = ""
    ml2_model: DeltaVModel | None = None
    ml2_ticket_unit_f: float = 0.0
    ml2_tapes: dict[str, Tape5m] | None = None
    ml2_flow: Flow5m | None = None
    ml2_bar_snapshots: list[BarSnapshot] = None  # type: ignore[assignment]
    entry_exec_notional_sum: Decimal = ZERO

    def __post_init__(self) -> None:
        super().__post_init__()
        self.first_eligible_bar_close_ms = self.origin_ms + (2 + self.entry_delay_bars) * MS_5M
        self.ml2_bar_snapshots = []

    @property
    @exact
    def executed_entry_vwap(self) -> Decimal | None:
        if self.open_qty_sum <= ZERO:
            return None
        return self.entry_exec_notional_sum / self.open_qty_sum

    @exact
    def book_step(
        self,
        step: life.Step,
        prev_state: life.State | None,
        prev_time_ms: int | None,
    ) -> None:
        super().book_step(step, prev_state, prev_time_ms)
        for p in step.postings:
            if p.delta and p.phase == "OPEN":
                self.entry_exec_notional_sum += abs(p.delta) * p.price

    @exact
    def decide(
        self,
        now_ms: int,
        bar_close_price: Decimal,
        state: life.State,
        path: V15AssetPath,
    ) -> tuple[life.Intent | life.Cancel, ...]:
        entry_submit_ms = self.origin_ms + self.entry_delay_bars * MS_5M

        # Handle entry latency (+entry_delay_bars 5m bars)
        if not self.entry_submitted:
            if now_ms < entry_submit_ms:
                return ()
            if now_ms != entry_submit_ms:
                raise ResearchError(
                    f"Expected delayed entry submit at {entry_submit_ms}, got {now_ms}"
                )
            self.entry_submitted = True
            # Guard against mark gapping past stop during entry latency window
            if (
                self.current_mark_px > ZERO
                and (self.current_mark_px - self.planned_stop) * self.side <= ZERO
            ):
                self.exit_reason = "REJECTED_DELAY_STOP_GAP"
                return ()
            return (
                life.Intent(
                    self.entry_key,
                    Decimal(self.side) * self.planned_qty,
                    stop=self.planned_stop,
                ),
            )

        # Handle pending delayed discretionary exit submission (+exit_delay_bars 5m bars)
        if self.exit_delay_bars > 0 and self.delayed_exit_submit_ms is not None:
            if state.quantity == ZERO and not state.orders:
                return ()
            if now_ms < self.delayed_exit_submit_ms:
                # Keep blocked_slots & 4H close tracking accurate while waiting
                if (
                    now_ms > self.origin_ms
                    and (now_ms - self.origin_ms) % MS_4H == 0
                    and (state.quantity != ZERO or bool(state.orders))
                ):
                    self.blocked_slots += 1
                    self.x3_last_4h_close = bar_close_price
                return ()
            # Delay elapsed -> submit the queued reduce-only flatten order now
            self.flattening = True
            self.exit_reason = self.delayed_exit_reason
            self.delayed_exit_submit_ms = None
            actions_out: list[life.Intent | life.Cancel] = []
            flat_prefix = f"{self.ep_id}:f"
            for o in state.orders:
                if not o.intent.key.startswith(flat_prefix) and o.cancel_ms is None:
                    actions_out.append(life.Cancel(o.intent.key))
            if state.quantity != ZERO:
                pending_red = sum(
                    (o.remaining for o in state.orders if o.intent.stop is None), ZERO
                )
                uncovered = abs(state.quantity) - pending_red
                if uncovered > ZERO:
                    self.flatten_seq += 1
                    delta = -uncovered if state.quantity > ZERO else uncovered
                    actions_out.append(
                        life.Intent(f"{self.ep_id}:f{self.flatten_seq}", delta, stop=None)
                    )
            return tuple(actions_out)

        was_flattening = self.flattening
        actions = super().decide(now_ms, bar_close_price, state, path)

        # Optional Anti-X4 ML-2 early exit check (only if ML-2 finalist passed all 9 gates)
        if (
            not self.flattening
            and not was_flattening
            and state.quantity != ZERO
            and not state.triggered
            and self.ml2_model is not None
            and self.ml2_tapes is not None
            and self.ml2_flow is not None
            and (now_ms - self.origin_ms) in {h * MS_1H for h in ML2_CHECKPOINT_HOURS}
        ):
            cp_h = (now_ms - self.origin_ms) // MS_1H
            tape = self.ml2_tapes[self.asset]
            k_last = tape.bar_index_for_open(now_ms - MS_5M)
            mv = bool(tape.mark_valid[k_last])
            mc = float(tape.m_close[k_last]) if mv else float("nan")
            ev = self.executed_entry_vwap
            cur_snap = BarSnapshot(
                open_ms=int(tape.time[k_last]),
                close_ms=now_ms,
                bar_idx=k_last,
                perp_close=float(tape.close[k_last]),
                mark_close=mc,
                mark_valid=mv,
                signed_open_qty=float(state.quantity),
                entry_vwap_to_date=float(ev) if ev is not None else float("nan"),
                cum_funding_usdt=float(self.funding_usdt),
                cum_fees_usdt=float(self.fees_usdt),
                cum_impact_usdt=float(self.impact_usdt),
                path_alive=True,
                stop_triggered=False,
                exit_triggered=False,
                exit_event="",
            )
            feats = compute_checkpoint_features(
                symbol=self.asset,
                side=self.side,
                origin_ms=self.origin_ms,
                checkpoint_h=cp_h,
                signal_close=float(self.signal_close),
                ticket_unit=self.ml2_ticket_unit_f,
                hard_bars_prefix=[*self.ml2_bar_snapshots, cur_snap],
                tapes=self.ml2_tapes,
                flow=self.ml2_flow,
            )
            vec = np.array([float(feats[k]) for k in ML2_FEATURE_NAMES], dtype=np.float64)
            if (
                feats["coverage_ok"]
                and np.isfinite(vec).all()
                and self.ml2_model.predict_one(vec) < 0.0
            ):
                self.flattening = True
                self.exit_reason = f"ML2_EXIT_{cp_h}H"
                actions_list = list(actions)
                pending_red = sum(
                    (o.remaining for o in state.orders if o.intent.stop is None), ZERO
                )
                uncovered = abs(state.quantity) - pending_red
                if uncovered > ZERO:
                    self.flatten_seq += 1
                    delta = -uncovered if state.quantity > ZERO else uncovered
                    actions_list.append(
                        life.Intent(f"{self.ep_id}:f{self.flatten_seq}", delta, stop=None)
                    )
                actions = tuple(actions_list)

        # Intercept newly triggered discretionary exit when exit_delay_bars > 0
        if self.exit_delay_bars > 0 and self.flattening and not was_flattening:
            self.delayed_exit_submit_ms = now_ms + self.exit_delay_bars * MS_5M
            self.delayed_exit_reason = self.exit_reason
            self.flattening = False
            self.exit_reason = ""
            # Strip flatten intents (keep any entry cancellations if present)
            flat_prefix = f"{self.ep_id}:f"
            kept = tuple(
                a
                for a in actions
                if not (isinstance(a, life.Intent) and a.key.startswith(flat_prefix))
            )
            return kept

        return actions


def _slot_from_record(rec: life.Record, start_ms: int) -> int:
    src = rec.source
    if src.startswith("open@"):
        k = (rec.time_ms - start_ms) // MS_5M
        return k * PHASES + OPEN
    if src.startswith("fund@"):
        k = (rec.time_ms - start_ms) // MS_5M
        return k * PHASES + FUND
    if src.startswith("low@"):
        k = (rec.time_ms - start_ms) // MS_5M - 1
        return k * PHASES + LOW
    if src.startswith("high@"):
        k = (rec.time_ms - start_ms) // MS_5M - 1
        return k * PHASES + HIGH
    # close@ or term@
    k = (rec.time_ms - start_ms) // MS_5M - 1
    return k * PHASES + CLOSE


@exact
def run_episode_stress_lifecycle(
    tape: Tape5m,
    *,
    bar_idx: int,
    side: int,
    atr_4h: Decimal,
    exit_spec: ExtendedExitPolicySpec,
    path: V15AssetPath,
    cash: Decimal,
    stop_px: Decimal,
    planned_qty: Decimal,
    start_ms: int,
    entry_delay_bars: int = 0,
    exit_delay_bars: int = 0,
    stop_slip_bps: Decimal = ZERO,
    max_bars_after_cap: int = 48,
    ml2_model: DeltaVModel | None = None,
    ml2_ticket_unit: Decimal = ZERO,
    ml2_tapes: dict[str, Tape5m] | None = None,
    ml2_flow: Flow5m | None = None,
) -> tuple[EpisodeResult, tuple[tuple[int, Decimal, Decimal], ...]]:
    """Ground-truth native ``lifecycle.replay`` episode runner for STRESS-S3 paths."""
    origin_ms = int(tape.time[bar_idx])
    budget = cash * path.config.risk_fraction
    sig_close = to_dec(tape.close[bar_idx - 1])
    sig_mark_ok = bool(tape.mark_valid[bar_idx - 1])

    cap_bars = exit_spec.cap_hours * 12
    last_k = min(tape.n_bars - 1, bar_idx + cap_bars + max_bars_after_cap)
    hit_tape_end = last_k == tape.n_bars - 1
    last_close_ms = int(tape.time[last_k]) + MS_5M

    f_lo = int(np.searchsorted(tape.ft, origin_ms, side="right"))
    f_hi = int(np.searchsorted(tape.ft, last_close_ms, side="right"))
    funding_times = tuple(int(x) for x in tape.ft[f_lo:f_hi])

    ep_id = (
        f"{path.asset}:{origin_ms}:{side}:{exit_spec.label}:"
        f"ed{entry_delay_bars}:xd{exit_delay_bars}:ss{stop_slip_bps}"
    )
    mgr = _StressEpisodeManager(
        asset=path.asset,
        origin_ms=origin_ms,
        side=side,
        exit_spec=exit_spec,  # type: ignore[arg-type]
        ep_id=ep_id,
        cash0=cash,
        budget=budget,
        entry_atr=atr_4h,
        signal_close=sig_close,
        planned_stop=stop_px,
        planned_qty=planned_qty,
        entry_delay_bars=entry_delay_bars,
        exit_delay_bars=exit_delay_bars,
        ml2_model=ml2_model,
        ml2_ticket_unit_f=float(ml2_ticket_unit),
        ml2_tapes=ml2_tapes,
        ml2_flow=ml2_flow,
    )

    terms = path.terms
    cap_frac = path.config.capacity_fraction
    probe_order = ("low", "high") if path.config.probes == "LOW_THEN_HIGH" else ("high", "low")
    quality = tape.quality
    prov = tape.source_tag

    rem_cap = ZERO
    current_bar_close_px = sig_close
    mark_gap_hit = not sig_mark_ok
    prev_state: life.State | None = None
    prev_time_ms: int | None = None
    settled_box: list[tuple[Decimal, int, bool]] = []
    postings_out: list[tuple[int, Decimal, Decimal]] = []
    prev_cash = cash
    prev_qty = ZERO
    stop_already_triggered = False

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

    def _eff_protective(k: int, field: str, tradable: bool) -> Decimal | None:
        if not tradable:
            return None
        raw = to_dec(getattr(tape, field)[k])
        if stop_slip_bps <= ZERO:
            return raw
        if field == "low" and side == 1 and (stop_already_triggered or raw <= stop_px):
            return shock_protective_price(raw, 1, stop_slip_bps, terms.tick)
        if field == "high" and side == -1 and (stop_already_triggered or raw >= stop_px):
            return shock_protective_price(raw, -1, stop_slip_bps, terms.tick)
        return raw

    def _record_stream():
        nonlocal rem_cap, current_bar_close_px, mark_gap_hit
        current_bar_close_px = sig_close
        m_init = tape.mark_price(bar_idx - 1, "close", allow_perp_proxy=True)
        assert m_init is not None
        mgr.current_mark_px = m_init
        yield _rec(
            origin_ms,
            f"dec@{bar_idx}",
            life.Observation(mark=m_init, allow_discretionary=False),
            allow_decision=True,
        )
        f_cursor = f_lo
        for k in range(bar_idx, last_k + 1):
            open_k = int(tape.time[k])
            close_k = open_k + MS_5M
            is_last = k == last_k
            tradable = bool(tape.volume[k] > 0.0)
            if not tape.mark_valid[k]:
                mark_gap_hit = True
            rem_cap = tape.bar_capacity(k, lot=terms.lot, capacity_fraction=cap_frac)

            m_open = tape.mark_price(k, "open", allow_perp_proxy=True)
            assert m_open is not None
            mgr.current_mark_px = m_open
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
                if not tape.mark_valid[k - 1]:
                    mark_gap_hit = True
                mgr.current_mark_px = m_prev
                yield _rec(
                    ft_ms,
                    f"fund@{ft_ms}",
                    life.Observation(
                        mark=m_prev,
                        rate=f_rate_d,
                        capacity=rem_cap if tradable else ZERO,
                        sequence="UNKNOWN" if tradable else None,
                        allow_discretionary=False,
                        protective_low=_eff_protective(k, "low", tradable),
                        protective_high=_eff_protective(k, "high", tradable),
                    ),
                )

            for field in probe_order:
                m_ext = tape.mark_price(k, field, allow_perp_proxy=True)
                assert m_ext is not None
                mgr.current_mark_px = m_ext
                p_ext = _eff_protective(k, field, tradable)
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
            mgr.current_mark_px = m_close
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
        nonlocal rem_cap, prev_state, prev_time_ms, prev_cash, prev_qty, stop_already_triggered
        slot = _slot_from_record(step.record, start_ms)
        for p in step.postings:
            if p.phase in ("OPEN", "EXIT", "PROTECTIVE", "FORCED") and p.delta:
                used = abs(p.delta)
                if used >= rem_cap > ZERO and (step.state.orders or step.state.triggered):
                    mgr.capacity_clipped = True
                rem_cap = max(ZERO, rem_cap - used)
            if p.funding or p.delta:
                dc = p.cash - prev_cash
                dq = p.quantity - prev_qty
                postings_out.append((slot, dc, dq))
                prev_cash = p.cash
                prev_qty = p.quantity
        if step.state.triggered:
            stop_already_triggered = True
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

        if (
            ml2_model is not None
            and step.record.source.startswith("close@")
            and step.record.time_ms < origin_ms + max(ML2_CHECKPOINT_HOURS) * MS_1H
        ):
            k_bar = int(step.record.source.split("@", 1)[1])
            if k_bar >= bar_idx:
                open_k = int(tape.time[k_bar])
                mv = bool(tape.mark_valid[k_bar])
                mc = float(tape.m_close[k_bar]) if mv else float("nan")
                ev = mgr.executed_entry_vwap
                mgr.ml2_bar_snapshots.append(
                    BarSnapshot(
                        open_ms=open_k,
                        close_ms=open_k + MS_5M,
                        bar_idx=k_bar,
                        perp_close=float(tape.close[k_bar]),
                        mark_close=mc,
                        mark_valid=mv,
                        signed_open_qty=float(step.state.quantity),
                        entry_vwap_to_date=float(ev) if ev is not None else float("nan"),
                        cum_funding_usdt=float(mgr.funding_usdt),
                        cum_fees_usdt=float(mgr.fees_usdt),
                        cum_impact_usdt=float(mgr.impact_usdt),
                        path_alive=True,
                        stop_triggered=False,
                        exit_triggered=False,
                        exit_event="",
                    )
                )

    try:
        life.replay(
            _record_stream(),
            _policy,
            cash=cash,
            terms=terms,
            execution=path.execution,
            funding_times=funding_times,
            scenario=path.config.priority,
            on_step=_on_step,
        )
    except _EpisodeSettled:
        pass

    if not settled_box:
        raise ResearchError(f"Stress episode {ep_id} failed to settle")
    final_cash, res_ms, unresolved = settled_box[-1]
    ep = mgr.build_result(
        path=path,
        final_cash=final_cash,
        resolution_ms=res_ms,
        unresolved_tail=unresolved,
        mark_gap_exposed=mark_gap_hit,
        strict_mark_gap_unsupported=False,
    )
    if ep.filled and (prev_qty != ZERO or prev_cash - cash != ep.net_usdt):
        raise ResearchError(f"Stress posting conservation mismatch on {ep_id}")
    return ep, tuple(postings_out)


# ---------------------------------------------------------------------------
# Shared-Margin Stress Portfolio Replay (P01..P12 + P16 Single-Asset Drop)
# ---------------------------------------------------------------------------


@exact
def simulate_v21_stress_path(
    tapes: dict[str, Tape5m],
    signals: dict[str, list[L3Signal]],
    variant: SurvivalVariant,
    stress: StressPathSpec,
    *,
    drop_asset: str | None = None,
    start_ms: int = OOS_START_MS,
    ml2_schedule: FoldModelSchedule | None = None,
    flows: dict[str, Flow5m] | None = None,
) -> tuple[PortfolioResult, dict[str, Any], list[dict[str, Any]]]:
    """Run one exact 5m Decimal shared-margin stress path and return (result, stats, daily_curves)."""
    active_tapes = make_funding_shocked_tapes(tapes, stress.funding_mult)
    active_signals = variant_signals_v21(variant, signals)
    if drop_asset is not None:
        active_tapes = {a: tp for a, tp in active_tapes.items() if a != drop_asset}
        active_signals = {a: sg for a, sg in active_signals.items() if a != drop_asset}

    spec = TIERS[variant.tier]
    if not active_tapes or set(active_signals) != set(active_tapes) or start_ms % MS_5M:
        raise ResearchError("Missing stress portfolio input or invalid start")
    ends = {t.last_close_ms for t in active_tapes.values()}
    if len(ends) != 1 or max(ends) >= DEV_CUTOFF_MS:
        raise LookaheadError("Misaligned or Holdout-reaching tape endpoint in stress replay")
    end_ms = ends.pop()
    bars = (end_ms - start_ms) // MS_5M

    exec_cfg = replace(SHORT72_CONFIG, capacity_fraction=stress.capacity_fraction)
    schedule: dict[int, dict[str, L3Signal]] = defaultdict(dict)
    paths: dict[str, V15AssetPath] = {}
    for a, tape in active_tapes.items():
        if tape.asset != a or tape.bar_index_for_open(start_ms) < 1:
            raise ResearchError("Asset or warmup mismatch")
        paths[a] = make_v15_path(a, cost=stress.cost, config=exec_cfg)
        for sig in active_signals[a]:
            t = sig.decision_ms
            if not (
                start_ms <= t < OOS_72H_FULL_DAY_END_EXCL_MS
                and t % MS_4H == 0
                and t + PURGE_72H_MS < DEV_CUTOFF_MS
                and tape.bar_index_for_open(t) == sig.bar_idx
                and a not in schedule[t]
            ):
                raise ResearchError("Duplicate, misaligned or out-of-calendar signal")
            schedule[t][a] = sig

    use_latency = stress.entry_delay_bars > 0 or stress.exit_delay_bars > 0
    use_stop_slip = stress.stop_slip_bps > ZERO

    trades: list[Trade] = []
    decisions: list[dict[str, Any]] = []
    events: list[tuple[int, str, int, Decimal, Decimal]] = []
    busy: dict[str, Trade] = {}
    quantities: dict[str, Decimal] = defaultdict(lambda: ZERO)
    cash = INITIAL
    forced_count = 0

    for t in sorted(schedule):
        slot = (t - start_ms) // MS_5M * PHASES
        while events and events[0][0] < slot:
            _, a, _, dc, dq = heappop(events)
            cash += dc
            quantities[a] += dq
        busy = {a: tr for a, tr in busy.items() if tr.episode.free_decision_ms > t}

        batch = schedule[t]
        nav, held = _compute_4h_marked_exposure(t, cash, quantities, busy, active_tapes)
        raw_batch = len(batch)
        side_counts = Counter(s.side for s in batch.values())

        tickets, rows = {}, {}
        for a, sig in sorted(batch.items()):
            same_side_batch = side_counts[sig.side]
            batch_mult = _HALF if (variant.batch_weight and same_side_batch == 1) else _ONE
            target = spec.per_trade_risk * batch_mult
            row: dict[str, Any] = {
                "ms": t,
                "asset": a,
                "side": sig.side,
                "policy": sig.exit_spec.label,
                "pre_nav": float(nav),
                "pre_gross": float(held.gross),
                "pre_signed": float(held.signed),
                "pre_leverage": float(held.leverage),
                "open_before": sum(bool(q) for q in quantities.values()),
                "target": float(target),
                "target_exact": str(target),
                "half": batch_mult < _ONE,
                "batch": raw_batch,
                "raw_batch": raw_batch,
                "same_side_batch": same_side_batch,
                "batch_mult": float(batch_mult),
                "dd_mult": 1.0,
                "dd_throttled": False,
                "hwm_4h": float(nav),
                "dd_4h": 0.0,
                "status": "BLOCKED",
                "reasons": [],
            }
            rows[a] = row
            decisions.append(row)
            if a in busy:
                row["reasons"] = ["SAME_SYMBOL"]
                continue
            ticket, reason = prepare(active_tapes[a], sig, paths[a], nav, target, "A")
            if ticket is None:
                row.update(reasons=["CAPACITY"], detail=reason)
                continue
            tickets[a] = replace(ticket, path=paths[a])

        grants = allocate_batch(spec, held, {a: v.request for a, v in tickets.items()})
        admit = {a: g.risk for a, g in grants.items() if g.risk}
        projected = Exposure(
            held.gross_a + sum(v for a, v in admit.items() if tickets[a].request.sleeve == "A"),
            held.gross + sum(admit.values()),
            held.signed + sum(tickets[a].signal.side * v for a, v in admit.items()),
            held.leverage + sum(tickets[a].request.leverage_per_risk * v for a, v in admit.items()),
        )
        if admit and (
            projected.gross_a > spec.sleeve_a_gross_cap
            or projected.gross > spec.combined_ab_gross_cap
            or abs(projected.signed) > spec.net_same_dir_cap
            or projected.leverage > spec.max_gross_leverage
        ):
            raise ResearchError(f"Stress admission cap violation at {t}: {projected}")

        sides = {1 if q > 0 else -1 for q in quantities.values() if q}
        for a, ticket in tickets.items():
            row, grant = rows[a], grants[a]
            row["allocated_risk"] = float(grant.risk)
            row["ceiling"] = str(grant.ceiling)
            row["reasons"] = list(grant.reasons)
            if not grant.risk:
                continue
            row.update(
                order_gross=float(projected.gross),
                order_net=float(abs(projected.signed)),
                order_leverage=float(projected.leverage),
            )
            sig, path, tape = ticket.signal, ticket.path, active_tapes[a]
            qty = (grant.risk / ticket.request.step).to_integral_value() * path.filters.resolve(
                t
            ).lot_step
            cap_k1 = sig.bar_idx + 1 + stress.entry_delay_bars
            cap_k2 = sig.bar_idx + 2 + stress.entry_delay_bars
            cap = tape.bar_capacity(
                cap_k1, lot=path.terms.lot, capacity_fraction=path.config.capacity_fraction
            )
            if not cap:
                cap = tape.bar_capacity(
                    cap_k2, lot=path.terms.lot, capacity_fraction=path.config.capacity_fraction
                )
            if cap * ticket.unit < FLOOR * D(row["target_exact"]) * nav:
                row["reasons"].append("CAPACITY")
                continue

            fold_model = ml2_schedule.model_for_origin(t)[1] if ml2_schedule is not None else None
            if use_latency or fold_model is not None:
                ep, posts = run_episode_stress_lifecycle(
                    tape,
                    bar_idx=sig.bar_idx,
                    side=sig.side,
                    atr_4h=sig.atr_4h,
                    exit_spec=sig.exit_spec,  # type: ignore[arg-type]
                    path=path,
                    cash=nav,
                    stop_px=ticket.stop,
                    planned_qty=qty,
                    start_ms=start_ms,
                    entry_delay_bars=stress.entry_delay_bars,
                    exit_delay_bars=stress.exit_delay_bars,
                    stop_slip_bps=stress.stop_slip_bps,
                    ml2_model=fold_model,
                    ml2_ticket_unit=ticket.unit,
                    ml2_tapes=tapes if fold_model is not None else None,
                    ml2_flow=flows[a] if (fold_model is not None and flows is not None) else None,
                )
            else:
                ep = ticket.price(tape, qty)
                if use_stop_slip and ep.stopped:
                    ep, posts = run_episode_stress_lifecycle(
                        tape,
                        bar_idx=sig.bar_idx,
                        side=sig.side,
                        atr_4h=sig.atr_4h,
                        exit_spec=sig.exit_spec,  # type: ignore[arg-type]
                        path=path,
                        cash=nav,
                        stop_px=ticket.stop,
                        planned_qty=qty,
                        start_ms=start_ms,
                        stop_slip_bps=stress.stop_slip_bps,
                    )
                else:
                    posts = _postings(ticket, ep, start_ms, tape) if ep.filled else ()

            if (
                ep.unresolved_tail
                or ep.resolution_ms >= DEV_CUTOFF_MS
                or ep.resolution_ms - t > PURGE_72H_MS
            ):
                raise ResearchError(f"Unsafe stress tail {a} {t} ({stress.path_id})")
            if ep.exit_reason == "FORCED":
                forced_count += 1
            if not ep.filled:
                row["reasons"].append(ep.exit_reason or "UNFILLED")
                continue

            tr = Trade(ticket, ep, posts)
            busy[a] = tr
            for j, (at, dc, dq) in enumerate(tr.postings):
                heappush(events, (at, a, j, dc, dq))
            trades.append(tr)
            if ep.filled_qty < qty:
                row["reasons"].append("CAPACITY")
            row["status"] = "CLIPPED" if row["reasons"] else "ADMITTED"
            row.update(
                qty=float(ep.filled_qty),
                planned_qty=float(qty),
                stop=float(ticket.stop),
                committed=float(tr.committed),
                initial_risk_ratio=float(tr.committed / nav),
                exit_ms=ep.resolution_ms,
                entry_ms=ep.first_fill_ms,
                exit=ep.exit_reason,
                net_pnl=float(ep.net_usdt),
                funding=float(ep.funding_usdt),
                mark_gap=ep.mark_gap_exposed,
            )
        filled = [r for r in rows.values() if r["status"] != "BLOCKED"]
        sides.update(r["side"] for r in filled)
        for row in filled:
            row["simultaneous"] = len(filled)
            row["hedged_third"] = row["open_before"] + len(filled) == 3 and len(sides) == 2

    for _, a, _, dc, dq in sorted(events):
        cash += dc
        quantities[a] += dq
    if any(quantities.values()) or cash != INITIAL + sum(tr.episode.net_usdt for tr in trades):
        raise ResearchError(f"Stress shared cash conservation failed ({stress.path_id})")

    last = max((tr.episode.resolution_ms for tr in trades), default=start_ms)
    if last < OOS_72H_FULL_DAY_END_EXCL_MS:
        bars = min(bars, (OOS_72H_FULL_DAY_END_EXCL_MS - start_ms) // MS_5M)

    result = PortfolioResult(trades, decisions, cash, start_ms, bars)
    stats, curves = score_v21(result, active_tapes, spec)
    stats["forced_closes"] = forced_count
    return result, stats, curves


# ---------------------------------------------------------------------------
# Calendar / Regime Robustness Derivations (LBWO, LB28DO, LBYO)
# ---------------------------------------------------------------------------


def compute_block_drop_robustness(
    daily_curves: list[dict[str, Any]],
    block_days: int,
) -> dict[str, Any]:
    """Compute exact leave-best-K-day-block-out compounded return and recomputed MaxDD."""
    blocks: dict[int, float] = {}
    day_block: list[int] = []
    for row in daily_curves:
        dt = datetime.fromisoformat(row["date"]).replace(tzinfo=UTC)
        b_id = int(dt.timestamp()) // 86400 // block_days
        day_block.append(b_id)
        blocks[b_id] = blocks.get(b_id, 1.0) * (1.0 + float(row["daily_return"]))

    best_block = max(blocks, key=lambda b: blocks[b])
    rem_nav = [1.0]
    for row, b_id in zip(daily_curves, day_block, strict=True):
        if b_id == best_block:
            rem_nav.append(rem_nav[-1])
        else:
            rem_nav.append(rem_nav[-1] * (1.0 + float(row["daily_return"])))
    nav_arr = np.asarray(rem_nav, dtype=np.float64)
    peak = np.maximum.accumulate(nav_arr)
    rem_dd = float(np.max(1.0 - nav_arr / peak))
    rem_ret = float(nav_arr[-1] - 1.0)
    return {
        "block_days": block_days,
        "best_block_id": int(best_block),
        "best_block_return": float(blocks[best_block] - 1.0),
        "net_return": rem_ret,
        "daily_max_dd": rem_dd,
        "return_over_dd": float(rem_ret / rem_dd) if rem_dd > 0 else None,
    }


def compute_lbyo_robustness(adv_stats: dict[str, Any]) -> dict[str, Any]:
    """Compute leave-best-year-out compounded return across (2023, 2024, 2025, 2026_stub)."""
    annual = adv_stats["annual"]
    years = ("2023", "2024", "2025", "2026_stub")
    best_yr = max(years, key=lambda y: float(annual[y]["net_return"]))
    rem_years = [y for y in years if y != best_yr]
    rem_ret = float(np.prod([1.0 + float(annual[y]["net_return"]) for y in rem_years]) - 1.0)
    rem_max_dd = float(max(float(annual[y]["max_dd"]) for y in rem_years))
    return {
        "best_year": best_yr,
        "best_year_return": float(annual[best_yr]["net_return"]),
        "net_return": rem_ret,
        "max_dd": rem_max_dd,
        "return_over_dd": float(rem_ret / rem_max_dd) if rem_max_dd > 0 else None,
        "remaining_years": {y: annual[y] for y in rem_years},
    }


# ---------------------------------------------------------------------------
# Native Decimal lifecycle.py Parity Across Stratified Stress Episodes (>= 40 distinct)
# ---------------------------------------------------------------------------


def verify_stress_native_parity(
    tapes: dict[str, Tape5m],
    stress_runs: list[tuple[str, StressPathSpec, str | None, PortfolioResult]],
    *,
    per_run_cap: int = 8,
    min_distinct_episodes: int = 40,
    ml2_schedule: FoldModelSchedule | None = None,
    flows: dict[str, Flow5m] | None = None,
) -> dict[str, Any]:
    """Verify exact native Decimal lifecycle.py parity across stratified stress episodes."""
    receipts: list[dict[str, Any]] = []
    distinct_episodes: set[tuple[str, int]] = set()
    by_category: Counter[str] = Counter()

    for finalist_name, stress, drop_asset, run in stress_runs:
        active_tapes = make_funding_shocked_tapes(tapes, stress.funding_mult)
        fills = [tr for tr in run.trades if tr.episode.filled]
        if not fills:
            continue
        # Prioritize stress-relevant episodes (stopped for stop-slip, clipped for capacity, etc.)
        if stress.category == "STOP_SLIPPAGE":
            candidates = [tr for tr in fills if tr.episode.stopped] or fills
        elif stress.category == "CAPACITY":
            candidates = [tr for tr in fills if tr.episode.capacity_clipped] or fills
        elif stress.category == "FUNDING_SHOCK":
            candidates = [tr for tr in fills if tr.episode.funding_usdt != ZERO] or fills
        else:
            candidates = fills

        # Prefer distinct (asset, origin_ms) episodes to comfortably exceed >= 40 distinct episodes
        unseen = [
            tr
            for tr in candidates
            if (tr.episode.asset, tr.episode.decision_ms) not in distinct_episodes
        ]
        pool = (
            unseen
            if len(unseen) >= per_run_cap
            else (unseen + [tr for tr in candidates if tr not in unseen])
        )
        picked_idx = np.linspace(0, len(pool) - 1, min(len(pool), per_run_cap), dtype=int)

        for idx in picked_idx:
            tr = pool[int(idx)]
            ep = tr.episode
            tape = active_tapes[ep.asset]
            fold_model = (
                ml2_schedule.model_for_origin(ep.decision_ms)[1]
                if ml2_schedule is not None
                else None
            )
            direct_ep, direct_posts = run_episode_stress_lifecycle(
                tape,
                bar_idx=tr.ticket.signal.bar_idx,
                side=ep.side,
                atr_4h=tr.ticket.signal.atr_4h,
                exit_spec=tr.ticket.signal.exit_spec,  # type: ignore[arg-type]
                path=tr.ticket.path,
                cash=tr.ticket.nav,
                stop_px=tr.ticket.stop,
                planned_qty=ep.planned_qty,
                start_ms=run.start_ms,
                entry_delay_bars=stress.entry_delay_bars,
                exit_delay_bars=stress.exit_delay_bars,
                stop_slip_bps=stress.stop_slip_bps,
                ml2_model=fold_model,
                ml2_ticket_unit=tr.ticket.unit,
                ml2_tapes=tapes if fold_model is not None else None,
                ml2_flow=flows[ep.asset]
                if (fold_model is not None and flows is not None)
                else None,
            )
            assert_short72_episode_parity(
                ep,
                direct_ep,
                ctx=f"STRESS {finalist_name} {stress.path_id} {ep.asset} {ep.decision_ms}",
            )
            if _key(ep) != _key(direct_ep) or tr.postings != direct_posts:
                raise ResearchError(
                    f"Stress native parity/posting flip on {finalist_name} {stress.path_id} {ep.decision_ms}"
                )
            distinct_episodes.add((ep.asset, ep.decision_ms))
            by_category[stress.category] += 1
            receipts.append(
                {
                    "finalist": finalist_name,
                    "path_id": stress.path_id,
                    "category": stress.category,
                    "drop_asset": drop_asset,
                    "asset": ep.asset,
                    "ms": ep.decision_ms,
                    "exit": ep.exit_reason,
                    "net": str(ep.net_usdt),
                    "decision_flips": 0,
                }
            )

    if len(distinct_episodes) < min_distinct_episodes:
        raise ResearchError(
            f"Insufficient distinct stress parity episodes: {len(distinct_episodes)} < {min_distinct_episodes}"
        )
    return {
        "checks": len(receipts),
        "distinct_episodes": len(distinct_episodes),
        "min_distinct_required": min_distinct_episodes,
        "decision_flips": 0,
        "by_category": dict(by_category),
        "distinct_keys": [[a, int(m)] for a, m in sorted(distinct_episodes)],
        "samples": receipts[:48],
    }


def evaluate_stress_finalist_verdict(
    finalist_name: str,
    paths_table: dict[str, dict[str, Any]],
    parity_ok: bool,
) -> dict[str, Any]:
    """Evaluate 16-path survival criteria and emit READY_FOR_SHADOW_AND_EXEC_LAB vs HOLD_STRESS."""
    exec_ids = [p.path_id for p in STRESS_16_PATHS if p.robustness_kind is None]
    robust_ids = [p.path_id for p in STRESS_16_PATHS if p.robustness_kind is not None]

    exec_pos = all(float(paths_table[pid]["net_return"]) > 0.0 for pid in exec_ids)
    robust_pos = all(float(paths_table[pid]["net_return"]) > 0.0 for pid in robust_ids)
    asset_drop_all_pos = all(
        float(v["net_return"]) > 0.0
        for v in paths_table["P16_ROBUST_SINGLE_ASSET_DROP"]["sub_table"].values()
    )
    zero_breaches = all(
        int(paths_table[pid].get("admission_breaches", 0)) == 0
        and int(paths_table[pid].get("forced_closes", 0)) == 0
        and int(paths_table[pid].get("unresolved", 0)) == 0
        for pid in exec_ids
    )
    adv_dd = float(paths_table["P02_COST_ADV_10BP"]["max_dd"])
    worst_exec_dd = float(max(float(paths_table[pid]["max_dd"]) for pid in exec_ids))
    dd_within_survival = bool(adv_dd < 0.45 and worst_exec_dd < 0.55)
    stress15_pos = float(paths_table["P04_COST_STRESS_15BP"]["net_return"]) > 0.0

    # Informational V2.1 target envelope check (< 30% ADV MaxDD & >= 18 bp/s ADV BE)
    adv_be = paths_table["P02_COST_ADV_10BP"].get("be_cost_bp_side")
    clears_v21_target_dd = bool(adv_dd < 0.30)
    clears_v21_target_be = bool(adv_be is not None and float(adv_be) >= 18.0)

    checks = {
        "all_12_exec_stress_paths_positive": exec_pos,
        "all_4_calendar_robust_paths_positive": robust_pos and asset_drop_all_pos,
        "stress_15bp_positive": stress15_pos,
        "zero_forced_breaches_or_unresolved": zero_breaches,
        "dd_within_survival_ceiling": dd_within_survival,
        "native_decimal_parity_zero_flips": parity_ok,
    }
    passed = all(checks.values())
    return {
        "finalist": finalist_name,
        "paths_positive_of_16": sum(
            1 for p in STRESS_16_PATHS if float(paths_table[p.path_id]["net_return"]) > 0.0
        ),
        "worst_exec_stress_path": min(
            exec_ids, key=lambda pid: float(paths_table[pid]["net_return"])
        ),
        "worst_exec_stress_return": float(
            min(float(paths_table[pid]["net_return"]) for pid in exec_ids)
        ),
        "worst_exec_stress_max_dd": worst_exec_dd,
        "worst_overall_path": min(
            (p.path_id for p in STRESS_16_PATHS),
            key=lambda pid: float(paths_table[pid]["net_return"]),
        ),
        "worst_overall_return": float(
            min(float(paths_table[p.path_id]["net_return"]) for p in STRESS_16_PATHS)
        ),
        "v21_target_envelope": {
            "adv_max_dd_lt_30pct": clears_v21_target_dd,
            "adv_be_ge_18bp": clears_v21_target_be,
        },
        "checks": checks,
        "recommendation": "READY_FOR_SHADOW_AND_EXEC_LAB" if passed else "HOLD_STRESS",
    }


def _compact_path_row(stress: StressPathSpec, stats: dict[str, Any]) -> dict[str, Any]:
    return {
        "path_id": stress.path_id,
        "category": stress.category,
        "description": stress.description,
        "net_return": float(stats["net_return"]),
        "cagr": float(stats["cagr"]),
        "max_dd": float(stats["max_dd"]),
        "return_over_dd": float(stats["return_over_dd"])
        if stats["return_over_dd"] is not None
        else None,
        "sharpe": float(stats["sharpe"]) if stats["sharpe"] is not None else None,
        "lbwo": float(stats["lbwo"]),
        "trades": int(stats["trades"]),
        "win_rate": float(stats["win_rate"]) if stats["win_rate"] is not None else None,
        "be_cost_bp_side": (
            float(stats["be_cost_bp_side"]) if stats.get("be_cost_bp_side") is not None else None
        ),
        "clipped_count": int(stats["clipped"]["count"]),
        "blocked_count": int(stats["blocked"]["count"]),
        "admission_breaches": int(stats["admission_breaches"]),
        "forced_closes": int(stats.get("forced_closes", 0)),
        "unresolved": int(stats["unresolved"]),
        "annual": stats["annual"],
    }


def run_stress_s3_for_finalist(
    finalist_name: str,
    tapes: dict[str, Tape5m],
    baseline_signals: dict[str, list[L3Signal]],
    *,
    variant_override: SurvivalVariant | None = None,
    ml2_schedule: FoldModelSchedule | None = None,
    flows: dict[str, Flow5m] | None = None,
) -> tuple[
    dict[str, dict[str, Any]], list[tuple[str, StressPathSpec, str | None, PortfolioResult]]
]:
    """Execute all 16 stress paths for one converged Sleeve A finalist."""
    variant = variant_override if variant_override is not None else VARIANT_BY_NAME[finalist_name]
    paths_table: dict[str, dict[str, Any]] = {}
    runs_for_parity: list[tuple[str, StressPathSpec, str | None, PortfolioResult]] = []

    adv_stats: dict[str, Any] | None = None
    adv_curves: list[dict[str, Any]] | None = None

    for stress in STRESS_16_PATHS:
        if stress.robustness_kind is None:
            run, stats, curves = simulate_v21_stress_path(
                tapes,
                baseline_signals,
                variant,
                stress,
                ml2_schedule=ml2_schedule,
                flows=flows,
            )
            paths_table[stress.path_id] = _compact_path_row(stress, stats)
            if stress.path_id == "P02_COST_ADV_10BP":
                adv_stats = stats
                adv_curves = curves
            # Register non-baseline execution stress paths for stratified native parity verification
            if stress.path_id in (
                "P03_COST_STRESS_12BP",
                "P04_COST_STRESS_15BP",
                "P05_LATENCY_ENTRY_PLUS_5M",
                "P06_LATENCY_EXIT_PLUS_5M",
                "P07_STOP_SLIP_PLUS_25BP",
                "P08_STOP_SLIP_PLUS_50BP",
                "P09_CAPACITY_5PCT",
                "P10_CAPACITY_2_5PCT",
                "P11_FUNDING_1_5X",
                "P12_FUNDING_2_0X",
            ):
                runs_for_parity.append((finalist_name, stress, None, run))
        elif stress.robustness_kind == "LBWO":
            assert adv_curves is not None
            r = compute_block_drop_robustness(adv_curves, 7)
            paths_table[stress.path_id] = {
                "path_id": stress.path_id,
                "category": stress.category,
                "description": stress.description,
                "net_return": r["net_return"],
                "max_dd": r["daily_max_dd"],
                "return_over_dd": r["return_over_dd"],
                "best_block_id": r["best_block_id"],
                "best_block_return": r["best_block_return"],
            }
        elif stress.robustness_kind == "LB28DO":
            assert adv_curves is not None
            r = compute_block_drop_robustness(adv_curves, 28)
            paths_table[stress.path_id] = {
                "path_id": stress.path_id,
                "category": stress.category,
                "description": stress.description,
                "net_return": r["net_return"],
                "max_dd": r["daily_max_dd"],
                "return_over_dd": r["return_over_dd"],
                "best_block_id": r["best_block_id"],
                "best_block_return": r["best_block_return"],
            }
        elif stress.robustness_kind == "LBYO":
            assert adv_stats is not None
            r = compute_lbyo_robustness(adv_stats)
            paths_table[stress.path_id] = {
                "path_id": stress.path_id,
                "category": stress.category,
                "description": stress.description,
                "net_return": r["net_return"],
                "max_dd": r["max_dd"],
                "return_over_dd": r["return_over_dd"],
                "best_year": r["best_year"],
                "best_year_return": r["best_year_return"],
                "remaining_years": r["remaining_years"],
            }
        elif stress.robustness_kind == "SINGLE_ASSET_DROP":
            sub_table: dict[str, dict[str, Any]] = {}
            for dropped in ASSETS:
                label = f"ex-{dropped.replace('USDT', '')}"
                d_run, d_stats, _ = simulate_v21_stress_path(
                    tapes,
                    baseline_signals,
                    variant,
                    STRESS_PATH_BY_ID["P02_COST_ADV_10BP"],
                    drop_asset=dropped,
                    ml2_schedule=ml2_schedule,
                    flows=flows,
                )
                sub_table[label] = {
                    "dropped_asset": dropped,
                    "net_return": float(d_stats["net_return"]),
                    "cagr": float(d_stats["cagr"]),
                    "max_dd": float(d_stats["max_dd"]),
                    "return_over_dd": float(d_stats["return_over_dd"])
                    if d_stats["return_over_dd"] is not None
                    else None,
                    "trades": int(d_stats["trades"]),
                    "annual": d_stats["annual"],
                }
                runs_for_parity.append(
                    (finalist_name, STRESS_PATH_BY_ID["P02_COST_ADV_10BP"], dropped, d_run)
                )
            worst_label = min(sub_table, key=lambda k: sub_table[k]["net_return"])
            worst = sub_table[worst_label]
            paths_table[stress.path_id] = {
                "path_id": stress.path_id,
                "category": stress.category,
                "description": stress.description,
                "worst_drop_label": worst_label,
                "worst_dropped_asset": worst["dropped_asset"],
                "net_return": worst["net_return"],
                "max_dd": worst["max_dd"],
                "return_over_dd": worst["return_over_dd"],
                "trades": worst["trades"],
                "sub_table": sub_table,
            }

    return paths_table, runs_for_parity


__all__ = [
    "STRESS_12_COST",
    "STRESS_15_COST",
    "STRESS_16_PATHS",
    "STRESS_BASE_FINALISTS",
    "STRESS_PATH_BY_ID",
    "StressCategory",
    "StressPathSpec",
    "compute_block_drop_robustness",
    "compute_lbyo_robustness",
    "evaluate_stress_finalist_verdict",
    "make_funding_shocked_tapes",
    "run_episode_stress_lifecycle",
    "run_stress_s3_for_finalist",
    "shock_protective_price",
    "simulate_v21_stress_path",
    "verify_stress_native_parity",
]
