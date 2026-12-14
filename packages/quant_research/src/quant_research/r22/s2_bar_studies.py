"""R22 S2 deterministic bar-level studies: ETH spot-supported recovery & BTC price discovery/retest.

Both studies execute through ``r22.replay_adapter`` and ``r22.lifecycle.replay`` with:
  - Distinct new identities and independent information rationales (zero reopening of
    closed R21 F1, H33/H34, Trial #34, legacy BR, R21 A-BTC/B-BTC, or F5_B_96H).
  - Effective-dated order filters applied ONLY at order generation time (P1-01), while
    raw mark and spot observations preserve exact observed Decimal precision.
  - Single-use non-anticipative per-bar liquidity budget conservation (P1-03).
  - Contemporaneous same-information controls plus Cash and complete consistently costed
    executable 1x passive BTC buy-and-hold account comparator (ADV-02).
  - Strict 1-to-1 DevGrantContract and CLI binding (P1-02): every selectable candidate
    variant, exit variant, activation latency, cost scenario, funding path, calendar, and
    single-use run identity is explicitly validated with zero silent fallback to defaults.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from pathlib import Path
from statistics import median
from types import MappingProxyType
from typing import Any, Literal

import pandas as pd

from .._common import HOUR, ZERO, D, ResearchError, digest, digest_text, exact
from ..ml_data.contracts import FRAME_MS
from .lifecycle import Cancel, Intent, Record, Scenario, State, Terms
from .market import (
    DEV_CUTOFF_MS,
    DEV_START_MS,
    InstrumentFilterSchedule,
    ProjectedStream,
    TermBasis,
    project_data03_stream,
    project_memory_stream,
)
from .replay_adapter import (
    ADVERSE_PROXY_COST,
    BASE_PROXY_COST,
    BPS_SCALE,
    COST_SCENARIO_CATALOG,
    BarExecutionMode,
    BarObservationContext,
    BarReplayBundle,
    CapacityBudgetMode,
    ExecutionCostSpec,
    IntrabarProbeOrder,
    OpportunityLogEntry,
    StudyComparisonReport,
    apply_effective_order_filter,
    build_bar_replay_bundle,
    compare_study_runs,
    detect_ranking_reversal,
    evaluate_replay,
    plan_target_transition,
    preslice_memory_frame,
    resolve_source_windows,
)

# ---------------------------------------------------------------------------
# Distinct study identity contracts (non-reopening boundaries)
# ---------------------------------------------------------------------------

EthExitVariant = Literal["FIXED_TARGET_EXPIRY", "SPOT_ACCEPTANCE_LOSS_EXIT"]
ALLOWED_ACTIVATION_LATENCIES_MS: tuple[int, ...] = (1_000, 300_000)
COMPULSORY_ACTIVATION_LATENCIES_MS: frozenset[int] = frozenset({1_000, 300_000})
COMPULSORY_FUNDING_SCENARIOS: frozenset[Scenario] = frozenset({"PROTECTIVE_FIRST", "FUNDING_FIRST"})
COMPULSORY_COST_SCENARIOS: frozenset[str] = frozenset({"BASE_PROXY", "ADVERSE_PROXY"})
REQUIRED_IMPLEMENTATION_FILES: tuple[str, ...] = (
    "_common.py",
    "lifecycle.py",
    "market.py",
    "replay_adapter.py",
    "s2_bar_studies.py",
)


def current_implementation_sha256() -> dict[str, str]:
    """Compute exact SHA-256 digests of the 5 material R22 S2-A implementation modules."""
    r22_dir = Path(__file__).resolve().parent
    module_paths = {
        "_common.py": r22_dir.parent / "_common.py",
        "lifecycle.py": r22_dir / "lifecycle.py",
        "market.py": r22_dir / "market.py",
        "replay_adapter.py": r22_dir / "replay_adapter.py",
        "s2_bar_studies.py": r22_dir / "s2_bar_studies.py",
    }
    return {
        name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in module_paths.items()
    }


@dataclass(frozen=True)
class StudyIdentitySpec:
    """Explicit identity, independent-information, and non-reopening declaration."""

    study_id: str
    instrument: str
    generator_kind: Literal["DETERMINISTIC"]
    candidate_id: str
    control_id: str
    excluded_closed_identities: tuple[str, ...]
    independent_information_rationale: str
    mechanism_rationale: str
    no_maker_fill_claim: bool


ETH_RECOVERY_STUDY_SPEC = StudyIdentitySpec(
    study_id="R22-S2-M1-ETH-RECOVERY",
    instrument="ETHUSDT",
    generator_kind="DETERMINISTIC",
    candidate_id="R22_ETH_SPOT_ACCEPT_RECOVERY_V1",
    control_id="R22_ETH_PERP_ONLY_RECOVERY_CTRL_V1",
    excluded_closed_identities=(
        "R21_F1_A",
        "R21_F1_B",
        "R21_F1_C",
        "R21_A_ETH",
        "H33",
        "H34",
        "TRIAL_34_QNET_4H_24H_V1",
        "F5_B_96H",
    ),
    independent_information_rationale=(
        "Requires contemporaneous independent Binance Spot ETHUSDT price-level acceptance "
        "and relative spot quote-volume participation across completed 5m bars relative to a "
        "frozen pre-recovery 1h spot anchor. Uses zero spot/perp taker-flow imbalance terms "
        "(distinct from closed H33/H34), zero R21 F1 EMA-efficiency/trade-count rules, and "
        "zero unconditional 4h linear quantile forecasts (distinct from closed Trial #34)."
    ),
    mechanism_rationale=(
        "Tests whether trend pullbacks confirmed by independent underlying spot acceptance "
        "produce higher unit-risk expectancy and account efficiency after executable taker "
        "costs than an identical perpetual-only recovery comparator."
    ),
    no_maker_fill_claim=True,
)

BTC_RETEST_STUDY_SPEC = StudyIdentitySpec(
    study_id="R22-S2-M2-BTC-RETEST",
    instrument="BTCUSDT",
    generator_kind="DETERMINISTIC",
    candidate_id="R22_BTC_SPOT_RETEST_WAIT_V1",
    control_id="R22_BTC_SPOT_FIRST_CONFIRM_CTRL_V1",
    excluded_closed_identities=(
        "LEGACY_BR_DIRECTION",
        "H33",
        "H34",
        "R21_A_BTC",
        "R21_B_BTC",
        "TRIAL_34_QNET_4H_24H_V1",
        "F5_B_96H",
    ),
    independent_information_rationale=(
        "Constructs a strictly causal pre-event spot range from completed Binance Spot "
        "BTCUSDT bars and requires multi-bar independent spot persistence beyond that level. "
        "Isolates the D2 wait-for-retest versus first-feasible-confirmation entry decision "
        "with explicit missed-entry accounting and zero taker-flow or basis-shock terms."
    ),
    mechanism_rationale=(
        "Tests whether waiting for a completed-bar causal retest and rejection of the "
        "pre-event spot level (entered aggressively as taker on the next feasible bar; "
        "zero maker-fill claim) improves net R per originating opportunity and complete "
        "account growth despite missed runaway breakouts."
    ),
    no_maker_fill_claim=True,
)


# ---------------------------------------------------------------------------
# Study 1: ETH Spot-Supported Recovery
# ---------------------------------------------------------------------------

DEFAULT_INITIAL_CASH = D("10000")
_D_TREND_MIN_RETURN = D("0.005")
_D_PB_MIN_ATR = D("0.40")
_D_PB_MAX_ATR = D("2.50")
_D_SPOT_VOL_RATIO = D("1.0")
_D_STOP_BUF_ATR = D("0.35")
_D_TARGET_R = D("2.0")
_D_RISK_FRAC = D("0.01")
_D_MAX_LEV = D("3.0")
_D_RETEST_ZONE_BPS = D("20.0")
_D_STOP_ATR_MULT = D("1.0")


@dataclass(frozen=True)
class EthRecoveryConfig:
    """Economically transparent parameters for ETH spot-supported recovery."""

    require_spot_acceptance: bool = True
    macro_bars: int = 48  # 4h in 5m bars (configurable for compact synthetic tests)
    macro_lookback: int = 3  # 3 completed macro blocks (12h) to establish trend structure
    trend_min_return: Decimal = _D_TREND_MIN_RETURN  # 0.5% directional displacement
    pullback_bars: int = 12  # 1h in 5m bars
    atr_blocks: int = 6  # completed pullback-sized blocks for ATR normalization
    pullback_min_atr: Decimal = _D_PB_MIN_ATR
    pullback_max_atr: Decimal = _D_PB_MAX_ATR
    accept_bars: int = 2  # consecutive completed base bars closing beyond frozen anchor
    setup_expiry_bars: int = 12  # 1h window for recovery acceptance
    spot_vol_lookback: int = 12
    spot_vol_ratio_min: Decimal = _D_SPOT_VOL_RATIO
    stop_buffer_atr: Decimal = _D_STOP_BUF_ATR
    target_r: Decimal = _D_TARGET_R
    max_hold_bars: int = 288  # 24h in 5m bars
    exit_on_spot_acceptance_loss: bool = False
    spot_loss_bars: int = 2
    risk_fraction: Decimal = _D_RISK_FRAC
    max_leverage: Decimal = _D_MAX_LEV
    allowed_sides: tuple[int, ...] = (1, -1)

    def __post_init__(self) -> None:
        if self.macro_bars < 2 or self.pullback_bars < 1 or self.accept_bars < 1:
            raise ResearchError("EthRecoveryConfig bar counts must be positive")
        if self.pullback_min_atr <= 0 or self.pullback_max_atr <= self.pullback_min_atr:
            raise ResearchError("Invalid pullback ATR bounds")
        if self.risk_fraction <= 0 or self.risk_fraction > D("0.25"):
            raise ResearchError("risk_fraction must be in (0, 0.25]")


@dataclass
class _BlockBar:
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    close_ms: int
    complete_spot: bool
    spot_open: Decimal | None
    spot_high: Decimal | None
    spot_low: Decimal | None
    spot_close: Decimal | None


@dataclass
class _EthPendingSetup:
    episode_id: str
    direction: int
    origin_time_ms: int
    perp_anchor: Decimal
    spot_anchor: Decimal | None
    raw_stop_price: Decimal
    expires_at_bar: int
    perp_accept_streak: int = 0
    spot_accept_streak: int = 0
    perp_accepted_ever: bool = False
    spot_halt_seen: bool = False
    resolved: bool = False


def make_eth_recovery_policy(
    config: EthRecoveryConfig,
    *,
    terms: Terms,
    cost_spec: ExecutionCostSpec,
    policy_id: str,
    study_id: str = ETH_RECOVERY_STUDY_SPEC.study_id,
    order_filter_schedule: InstrumentFilterSchedule | None = None,
) -> Callable[
    [BarReplayBundle],
    tuple[Callable[[Record, State], tuple[Intent | Cancel, ...]], list[OpportunityLogEntry]],
]:
    """Build a fresh stateful policy factory for ETH spot-supported recovery (candidate or control)."""
    execution = cost_spec.to_lifecycle_execution()

    def factory(
        bundle: BarReplayBundle,
    ) -> tuple[Callable[[Record, State], tuple[Intent | Cancel, ...]], list[OpportunityLogEntry]]:
        opp_log: list[OpportunityLogEntry] = []
        macro_blocks: deque[_BlockBar] = deque(maxlen=max(config.macro_lookback + 2, 8))
        pb_blocks: deque[_BlockBar] = deque(maxlen=max(config.atr_blocks + 2, 12))
        spot_qvols: deque[Decimal] = deque(maxlen=max(config.spot_vol_lookback, 4))

        macro_buf: list[BarObservationContext] = []
        pb_buf: list[BarObservationContext] = []

        active_setup: _EthPendingSetup | None = None
        active_position_ep: dict[str, Any] | None = None
        order_seq = 0
        bar_counter = 0

        def _collapse_block(buf: list[BarObservationContext]) -> _BlockBar:
            spot_ok = all(b.spot_available and b.spot_close is not None for b in buf)
            return _BlockBar(
                open=buf[0].perp_open,
                high=max(b.perp_high for b in buf),
                low=min(b.perp_low for b in buf),
                close=buf[-1].perp_close,
                close_ms=buf[-1].close_ms,
                complete_spot=spot_ok,
                spot_open=buf[0].spot_open if spot_ok else None,
                spot_high=max(b.spot_high for b in buf if b.spot_high is not None)
                if spot_ok
                else None,
                spot_low=min(b.spot_low for b in buf if b.spot_low is not None)
                if spot_ok
                else None,
                spot_close=buf[-1].spot_close if spot_ok else None,
            )

        def _compute_pb_atr() -> Decimal | None:
            if len(pb_blocks) < config.atr_blocks:
                return None
            recent = list(pb_blocks)[-config.atr_blocks :]
            trs: list[Decimal] = []
            for idx, blk in enumerate(recent):
                if idx == 0:
                    tr = blk.high - blk.low
                else:
                    prev_c = recent[idx - 1].close
                    tr = max(blk.high - blk.low, abs(blk.high - prev_c), abs(blk.low - prev_c))
                trs.append(tr)
            return sum(trs, ZERO) / D(len(trs))

        def _macro_trend_dir() -> int:
            if len(macro_blocks) < config.macro_lookback:
                return 0
            recent = list(macro_blocks)[-config.macro_lookback :]
            start_px = recent[0].open
            end_px = recent[-1].close
            if start_px <= 0:
                return 0
            ret = (end_px - start_px) / start_px
            if ret >= config.trend_min_return:
                return 1
            if ret <= -config.trend_min_return:
                return -1
            return 0

        def _size_and_filter(
            state: State, ctx: BarObservationContext, side: int, raw_stop: Decimal
        ) -> tuple[Decimal, Decimal]:
            # First resolve stop against effective order tick, then size on quantized stop distance.
            stop_px, _ = apply_effective_order_filter(
                instrument=bundle.instrument,
                ts_ms=ctx.available_ms,
                raw_stop=raw_stop,
                raw_qty=terms.lot,
                ref_price=ctx.perp_close,
                side=side,
                base_terms=terms,
                schedule=order_filter_schedule,
            )
            quote_px, _ = execution.quote(ctx.perp_close, side)
            stop_dist = abs(quote_px - stop_px)
            if stop_dist <= 0 or state.nav <= 0:
                return stop_px, ZERO
            risk_qty = (state.nav * config.risk_fraction) / stop_dist
            lev_qty = (state.nav * config.max_leverage) / ctx.mark_close
            return apply_effective_order_filter(
                instrument=bundle.instrument,
                ts_ms=ctx.available_ms,
                raw_stop=raw_stop,
                raw_qty=min(risk_qty, lev_qty),
                ref_price=ctx.perp_close,
                side=side,
                base_terms=terms,
                schedule=order_filter_schedule,
            )

        @exact
        def policy(row: Record, state: State) -> tuple[Intent | Cancel, ...]:
            nonlocal active_setup, active_position_ep, order_seq, bar_counter
            ctx = bundle.context_by_source.get(row.source)
            if ctx is None:
                return ()
            bar_counter += 1

            if ctx.gap_before:
                macro_buf.clear()
                pb_buf.clear()
                if active_setup is not None and not active_setup.resolved:
                    active_setup.resolved = True
                    opp_log.append(
                        OpportunityLogEntry(
                            episode_id=active_setup.episode_id,
                            study_id=study_id,
                            policy_id=policy_id,
                            direction=active_setup.direction,
                            origin_time_ms=active_setup.origin_time_ms,
                            decision_time_ms=ctx.available_ms,
                            disposition="INVALIDATED_BEFORE_ENTRY",
                            notes="gap_before_reset",
                        )
                    )
                    active_setup = None

            if (
                ctx.spot_available
                and ctx.spot_quote_volume is not None
                and ctx.spot_quote_volume > 0
            ):
                spot_qvols.append(ctx.spot_quote_volume)

            macro_buf.append(ctx)
            if len(macro_buf) == config.macro_bars:
                macro_blocks.append(_collapse_block(macro_buf))
                macro_buf.clear()

            completed_pb: _BlockBar | None = None
            pb_buf.append(ctx)
            if len(pb_buf) == config.pullback_bars:
                completed_pb = _collapse_block(pb_buf)
                pb_blocks.append(completed_pb)
                pb_buf.clear()

            if state.quantity == 0 and not state.orders:
                active_position_ep = None

            actions: list[Intent | Cancel] = []
            if state.quantity != 0:
                side = 1 if state.quantity > 0 else -1
                if active_position_ep is None:
                    active_position_ep = {
                        "entry_ref": ctx.perp_close,
                        "stop_dist": abs(ctx.perp_close - state.stop)
                        if state.stop is not None
                        else D("1"),
                        "spot_anchor": None,
                        "bars_held": 0,
                        "spot_loss_streak": 0,
                    }
                active_position_ep["bars_held"] += 1
                should_exit = False
                if (
                    ctx.perp_close - active_position_ep["entry_ref"]
                ) * side >= config.target_r * active_position_ep["stop_dist"]:
                    should_exit = True
                if active_position_ep["bars_held"] >= config.max_hold_bars:
                    should_exit = True
                if (
                    config.exit_on_spot_acceptance_loss
                    and active_position_ep["spot_anchor"] is not None
                    and ctx.spot_available
                    and ctx.spot_close is not None
                ):
                    if (ctx.spot_close - active_position_ep["spot_anchor"]) * side < 0:
                        active_position_ep["spot_loss_streak"] += 1
                    else:
                        active_position_ep["spot_loss_streak"] = 0
                    if active_position_ep["spot_loss_streak"] >= config.spot_loss_bars:
                        should_exit = True

                if should_exit:
                    order_seq += 1
                    actions.extend(
                        plan_target_transition(
                            state,
                            desired_coins=ZERO,
                            desired_stop=None,
                            key_prefix=f"{policy_id}:x{order_seq}",
                        )
                    )

            if not ctx.in_eval_window or ctx.is_warmup:
                return tuple(actions)

            # 1. Evaluate existing pending recovery setup.
            if active_setup is not None and not active_setup.resolved:
                side = active_setup.direction
                invalidated = (side == 1 and ctx.perp_low <= active_setup.raw_stop_price) or (
                    side == -1 and ctx.perp_high >= active_setup.raw_stop_price
                )
                if invalidated:
                    active_setup.resolved = True
                    opp_log.append(
                        OpportunityLogEntry(
                            episode_id=active_setup.episode_id,
                            study_id=study_id,
                            policy_id=policy_id,
                            direction=side,
                            origin_time_ms=active_setup.origin_time_ms,
                            decision_time_ms=ctx.available_ms,
                            disposition="INVALIDATED_BEFORE_ENTRY",
                            notes="stop_breached_before_acceptance",
                        )
                    )
                    active_setup = None
                else:
                    if (ctx.perp_close - active_setup.perp_anchor) * side > 0:
                        active_setup.perp_accept_streak += 1
                    else:
                        active_setup.perp_accept_streak = 0

                    perp_ready = active_setup.perp_accept_streak >= config.accept_bars
                    if perp_ready:
                        active_setup.perp_accepted_ever = True

                    if not ctx.spot_available or ctx.spot_close is None:
                        active_setup.spot_halt_seen = True
                        active_setup.spot_accept_streak = 0
                    elif active_setup.spot_anchor is not None:
                        if (ctx.spot_close - active_setup.spot_anchor) * side > 0:
                            active_setup.spot_accept_streak += 1
                        else:
                            active_setup.spot_accept_streak = 0

                    spot_vol_ok = True
                    if (
                        config.require_spot_acceptance
                        and ctx.spot_quote_volume is not None
                        and len(spot_qvols) >= 3
                    ):
                        med_vol = Decimal(str(median(list(spot_qvols))))
                        if med_vol > 0:
                            spot_vol_ok = (
                                ctx.spot_quote_volume >= config.spot_vol_ratio_min * med_vol
                            )

                    spot_ready = (
                        active_setup.spot_anchor is not None
                        and ctx.spot_available
                        and active_setup.spot_accept_streak >= config.accept_bars
                        and spot_vol_ok
                    )

                    trigger_now = (
                        (perp_ready and spot_ready)
                        if config.require_spot_acceptance
                        else perp_ready
                    )

                    if trigger_now:
                        active_setup.resolved = True
                        if state.quantity != 0 or state.orders:
                            opp_log.append(
                                OpportunityLogEntry(
                                    episode_id=active_setup.episode_id,
                                    study_id=study_id,
                                    policy_id=policy_id,
                                    direction=side,
                                    origin_time_ms=active_setup.origin_time_ms,
                                    decision_time_ms=ctx.available_ms,
                                    disposition="DISPLACED_OCCUPIED",
                                    notes="occupied_at_trigger",
                                )
                            )
                        else:
                            stop_px, qty = _size_and_filter(
                                state, ctx, side, active_setup.raw_stop_price
                            )
                            if qty <= 0 or (ctx.mark_close - stop_px) * side <= 0:
                                opp_log.append(
                                    OpportunityLogEntry(
                                        episode_id=active_setup.episode_id,
                                        study_id=study_id,
                                        policy_id=policy_id,
                                        direction=side,
                                        origin_time_ms=active_setup.origin_time_ms,
                                        decision_time_ms=ctx.available_ms,
                                        disposition="REJECTED_MARGIN",
                                        notes="zero_lot_min_notional_or_invalid_stop_side",
                                    )
                                )
                            else:
                                order_seq += 1
                                key_prefix = f"{policy_id}:e{order_seq}"
                                planned_actions = plan_target_transition(
                                    state,
                                    desired_coins=qty * side,
                                    desired_stop=stop_px,
                                    key_prefix=key_prefix,
                                )
                                entry_key = (
                                    planned_actions[0].key
                                    if planned_actions and isinstance(planned_actions[0], Intent)
                                    else None
                                )
                                actions.extend(planned_actions)
                                active_position_ep = {
                                    "entry_ref": ctx.perp_close,
                                    "stop_dist": abs(ctx.perp_close - stop_px),
                                    "spot_anchor": active_setup.spot_anchor,
                                    "bars_held": 0,
                                    "spot_loss_streak": 0,
                                }
                                opp_log.append(
                                    OpportunityLogEntry(
                                        episode_id=active_setup.episode_id,
                                        study_id=study_id,
                                        policy_id=policy_id,
                                        direction=side,
                                        origin_time_ms=active_setup.origin_time_ms,
                                        decision_time_ms=ctx.available_ms,
                                        disposition="FILLED",
                                        entry_order_key=entry_key,
                                        planned_stop=stop_px,
                                    )
                                )
                        active_setup = None
                    elif bar_counter >= active_setup.expires_at_bar:
                        active_setup.resolved = True
                        if config.require_spot_acceptance and active_setup.spot_halt_seen:
                            disp = "DECLINED_SPOT_HALT"
                        elif config.require_spot_acceptance and active_setup.perp_accepted_ever:
                            disp = "DECLINED_SPOT_UNSUPPORTED"
                        else:
                            disp = "EXPIRED_UNFILLED"
                        opp_log.append(
                            OpportunityLogEntry(
                                episode_id=active_setup.episode_id,
                                study_id=study_id,
                                policy_id=policy_id,
                                direction=side,
                                origin_time_ms=active_setup.origin_time_ms,
                                decision_time_ms=ctx.available_ms,
                                disposition=disp,
                                notes="setup_window_expired",
                            )
                        )
                        active_setup = None

            # 2. Detect newly completed 1h corrective excursion against 4h structure.
            if active_setup is None and completed_pb is not None:
                trend_dir = _macro_trend_dir()
                atr = _compute_pb_atr()
                if trend_dir in config.allowed_sides and atr is not None and atr > 0:
                    pb_move = (completed_pb.open - completed_pb.close) * trend_dir
                    if config.pullback_min_atr * atr <= pb_move <= config.pullback_max_atr * atr:
                        ep_id = f"eth_rec:{completed_pb.close_ms}:{'L' if trend_dir > 0 else 'S'}"
                        if trend_dir == 1:
                            perp_anchor = completed_pb.high
                            spot_anchor = completed_pb.spot_high
                            raw_stop = completed_pb.low - config.stop_buffer_atr * atr
                        else:
                            perp_anchor = completed_pb.low
                            spot_anchor = completed_pb.spot_low
                            raw_stop = completed_pb.high + config.stop_buffer_atr * atr
                        active_setup = _EthPendingSetup(
                            episode_id=ep_id,
                            direction=trend_dir,
                            origin_time_ms=completed_pb.close_ms,
                            perp_anchor=perp_anchor,
                            spot_anchor=spot_anchor,
                            raw_stop_price=raw_stop,
                            expires_at_bar=bar_counter + config.setup_expiry_bars,
                            spot_halt_seen=not completed_pb.complete_spot,
                        )

            return tuple(actions)

        return policy, opp_log

    return factory


# ---------------------------------------------------------------------------
# Study 2: BTC Spot-Led Price Discovery & Retest
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BtcRetestConfig:
    """Parameters for BTC spot-led price discovery: first-confirm vs wait-for-retest."""

    entry_mode: Literal["WAIT_RETEST", "FIRST_CONFIRM"] = "WAIT_RETEST"
    level_lookback_bars: int = 24  # 2h pre-event level in 5m bars
    atr_lookback_bars: int = 12
    persist_bars: int = 2  # consecutive completed spot+perp closes beyond pre-event level
    retest_window_bars: int = 12  # 1h window to wait for causal retest
    retest_zone_bps: Decimal = _D_RETEST_ZONE_BPS  # 20 bps retest zone around spot_level
    invalidation_buffer_atr: Decimal = _D_STOP_BUF_ATR
    stop_atr_mult: Decimal = _D_STOP_ATR_MULT
    target_r: Decimal = _D_TARGET_R
    loss_accept_bars: int = 2
    max_hold_bars: int = 144  # 12h in 5m bars
    cooldown_bars: int = 4  # avoid re-emitting duplicate episode on same excursion
    risk_fraction: Decimal = _D_RISK_FRAC
    max_leverage: Decimal = _D_MAX_LEV
    allowed_sides: tuple[int, ...] = (1, -1)

    def __post_init__(self) -> None:
        if self.level_lookback_bars < 3 or self.persist_bars < 1 or self.retest_window_bars < 1:
            raise ResearchError("BtcRetestConfig lookback/persistence/window must be positive")
        if self.risk_fraction <= 0 or self.risk_fraction > D("0.25"):
            raise ResearchError("risk_fraction must be in (0, 0.25]")


@dataclass
class _BtcRetestWait:
    episode_id: str
    direction: int
    origin_time_ms: int
    spot_level: Decimal
    perp_level: Decimal
    raw_stop_price: Decimal
    invalidation_price: Decimal
    expires_at_bar: int


def make_btc_retest_policy(
    config: BtcRetestConfig,
    *,
    terms: Terms,
    cost_spec: ExecutionCostSpec,
    policy_id: str,
    study_id: str = BTC_RETEST_STUDY_SPEC.study_id,
    order_filter_schedule: InstrumentFilterSchedule | None = None,
) -> Callable[
    [BarReplayBundle],
    tuple[Callable[[Record, State], tuple[Intent | Cancel, ...]], list[OpportunityLogEntry]],
]:
    """Build a fresh stateful policy factory for BTC price discovery/retest (candidate or control)."""
    execution = cost_spec.to_lifecycle_execution()

    def factory(
        bundle: BarReplayBundle,
    ) -> tuple[Callable[[Record, State], tuple[Intent | Cancel, ...]], list[OpportunityLogEntry]]:
        opp_log: list[OpportunityLogEntry] = []
        history: deque[BarObservationContext] = deque(
            maxlen=max(config.level_lookback_bars + config.persist_bars + 4, 32)
        )
        wait_state: _BtcRetestWait | None = None
        active_pos: dict[str, Any] | None = None
        order_seq = 0
        bar_counter = 0
        last_episode_bar = -(10**9)

        def _compute_atr() -> Decimal | None:
            if len(history) < config.atr_lookback_bars:
                return None
            recent = list(history)[-config.atr_lookback_bars :]
            trs: list[Decimal] = []
            for idx, b in enumerate(recent):
                if idx == 0:
                    tr = b.perp_high - b.perp_low
                else:
                    prev_c = recent[idx - 1].perp_close
                    tr = max(
                        b.perp_high - b.perp_low,
                        abs(b.perp_high - prev_c),
                        abs(b.perp_low - prev_c),
                    )
                trs.append(tr)
            return sum(trs, ZERO) / D(len(trs))

        def _size_and_filter(
            state: State, ctx: BarObservationContext, side: int, raw_stop: Decimal
        ) -> tuple[Decimal, Decimal]:
            stop_px, _ = apply_effective_order_filter(
                instrument=bundle.instrument,
                ts_ms=ctx.available_ms,
                raw_stop=raw_stop,
                raw_qty=terms.lot,
                ref_price=ctx.perp_close,
                side=side,
                base_terms=terms,
                schedule=order_filter_schedule,
            )
            quote_px, _ = execution.quote(ctx.perp_close, side)
            stop_dist = abs(quote_px - stop_px)
            if stop_dist <= 0 or state.nav <= 0:
                return stop_px, ZERO
            risk_qty = (state.nav * config.risk_fraction) / stop_dist
            lev_qty = (state.nav * config.max_leverage) / ctx.mark_close
            return apply_effective_order_filter(
                instrument=bundle.instrument,
                ts_ms=ctx.available_ms,
                raw_stop=raw_stop,
                raw_qty=min(risk_qty, lev_qty),
                ref_price=ctx.perp_close,
                side=side,
                base_terms=terms,
                schedule=order_filter_schedule,
            )

        def _submit_entry(
            state: State,
            ctx: BarObservationContext,
            *,
            ep_id: str,
            side: int,
            origin_ms: int,
            raw_stop: Decimal,
            spot_level: Decimal,
        ) -> tuple[Intent | Cancel, ...]:
            nonlocal order_seq, active_pos
            if state.quantity != 0 or state.orders:
                opp_log.append(
                    OpportunityLogEntry(
                        episode_id=ep_id,
                        study_id=study_id,
                        policy_id=policy_id,
                        direction=side,
                        origin_time_ms=origin_ms,
                        decision_time_ms=ctx.available_ms,
                        disposition="DISPLACED_OCCUPIED",
                        notes="occupied_at_entry",
                    )
                )
                return ()
            stop_px, qty = _size_and_filter(state, ctx, side, raw_stop)
            if qty <= 0 or (ctx.mark_close - stop_px) * side <= 0:
                opp_log.append(
                    OpportunityLogEntry(
                        episode_id=ep_id,
                        study_id=study_id,
                        policy_id=policy_id,
                        direction=side,
                        origin_time_ms=origin_ms,
                        decision_time_ms=ctx.available_ms,
                        disposition="REJECTED_MARGIN",
                        notes="zero_lot_min_notional_or_invalid_stop_side",
                    )
                )
                return ()
            order_seq += 1
            planned = plan_target_transition(
                state,
                desired_coins=qty * side,
                desired_stop=stop_px,
                key_prefix=f"{policy_id}:e{order_seq}",
            )
            entry_key = planned[0].key if planned and isinstance(planned[0], Intent) else None
            active_pos = {
                "entry_ref": ctx.perp_close,
                "stop_dist": abs(ctx.perp_close - stop_px),
                "spot_level": spot_level,
                "bars_held": 0,
                "loss_streak": 0,
            }
            opp_log.append(
                OpportunityLogEntry(
                    episode_id=ep_id,
                    study_id=study_id,
                    policy_id=policy_id,
                    direction=side,
                    origin_time_ms=origin_ms,
                    decision_time_ms=ctx.available_ms,
                    disposition="FILLED",
                    entry_order_key=entry_key,
                    planned_stop=stop_px,
                )
            )
            return planned

        @exact
        def policy(row: Record, state: State) -> tuple[Intent | Cancel, ...]:
            nonlocal wait_state, active_pos, order_seq, bar_counter, last_episode_bar
            ctx = bundle.context_by_source.get(row.source)
            if ctx is None:
                return ()
            bar_counter += 1

            if ctx.gap_before:
                history.clear()
                if wait_state is not None:
                    opp_log.append(
                        OpportunityLogEntry(
                            episode_id=wait_state.episode_id,
                            study_id=study_id,
                            policy_id=policy_id,
                            direction=wait_state.direction,
                            origin_time_ms=wait_state.origin_time_ms,
                            decision_time_ms=ctx.available_ms,
                            disposition="INVALIDATED_BEFORE_ENTRY",
                            notes="gap_before_reset",
                        )
                    )
                    wait_state = None

            if state.quantity == 0 and not state.orders:
                active_pos = None

            actions: list[Intent | Cancel] = []
            if state.quantity != 0:
                side = 1 if state.quantity > 0 else -1
                if active_pos is None:
                    active_pos = {
                        "entry_ref": ctx.perp_close,
                        "stop_dist": abs(ctx.perp_close - state.stop)
                        if state.stop is not None
                        else D("1"),
                        "spot_level": None,
                        "bars_held": 0,
                        "loss_streak": 0,
                    }
                active_pos["bars_held"] += 1
                should_exit = False
                if (
                    ctx.perp_close - active_pos["entry_ref"]
                ) * side >= config.target_r * active_pos["stop_dist"]:
                    should_exit = True
                if active_pos["bars_held"] >= config.max_hold_bars:
                    should_exit = True
                if (
                    active_pos["spot_level"] is not None
                    and ctx.spot_available
                    and ctx.spot_close is not None
                ):
                    if (ctx.spot_close - active_pos["spot_level"]) * side < 0:
                        active_pos["loss_streak"] += 1
                    else:
                        active_pos["loss_streak"] = 0
                    if active_pos["loss_streak"] >= config.loss_accept_bars:
                        should_exit = True
                if should_exit:
                    order_seq += 1
                    actions.extend(
                        plan_target_transition(
                            state,
                            desired_coins=ZERO,
                            desired_stop=None,
                            key_prefix=f"{policy_id}:x{order_seq}",
                        )
                    )

            history.append(ctx)

            if not ctx.in_eval_window or ctx.is_warmup:
                return tuple(actions)

            if wait_state is not None:
                side = wait_state.direction
                if (
                    not ctx.spot_available
                    or ctx.spot_close is None
                    or ctx.spot_low is None
                    or ctx.spot_high is None
                ):
                    opp_log.append(
                        OpportunityLogEntry(
                            episode_id=wait_state.episode_id,
                            study_id=study_id,
                            policy_id=policy_id,
                            direction=side,
                            origin_time_ms=wait_state.origin_time_ms,
                            decision_time_ms=ctx.available_ms,
                            disposition="DECLINED_SPOT_HALT",
                            notes="spot_halt_during_retest_wait",
                        )
                    )
                    wait_state = None
                else:
                    zone = wait_state.spot_level * (config.retest_zone_bps / BPS_SCALE)
                    lost_acceptance = (ctx.spot_close - wait_state.invalidation_price) * side <= 0
                    if lost_acceptance:
                        opp_log.append(
                            OpportunityLogEntry(
                                episode_id=wait_state.episode_id,
                                study_id=study_id,
                                policy_id=policy_id,
                                direction=side,
                                origin_time_ms=wait_state.origin_time_ms,
                                decision_time_ms=ctx.available_ms,
                                disposition="INVALIDATED_BEFORE_ENTRY",
                                notes="loss_of_spot_acceptance_before_retest",
                            )
                        )
                        wait_state = None
                    else:
                        if side == 1:
                            retest_valid = (
                                ctx.spot_low <= wait_state.spot_level + zone
                                and ctx.spot_low > wait_state.invalidation_price
                                and ctx.spot_close > wait_state.spot_level
                            )
                        else:
                            retest_valid = (
                                ctx.spot_high >= wait_state.spot_level - zone
                                and ctx.spot_high < wait_state.invalidation_price
                                and ctx.spot_close < wait_state.spot_level
                            )
                        if retest_valid:
                            actions.extend(
                                _submit_entry(
                                    state,
                                    ctx,
                                    ep_id=wait_state.episode_id,
                                    side=side,
                                    origin_ms=wait_state.origin_time_ms,
                                    raw_stop=wait_state.raw_stop_price,
                                    spot_level=wait_state.spot_level,
                                )
                            )
                            wait_state = None
                        elif bar_counter >= wait_state.expires_at_bar:
                            opp_log.append(
                                OpportunityLogEntry(
                                    episode_id=wait_state.episode_id,
                                    study_id=study_id,
                                    policy_id=policy_id,
                                    direction=side,
                                    origin_time_ms=wait_state.origin_time_ms,
                                    decision_time_ms=ctx.available_ms,
                                    disposition="MISSED_NO_RETEST",
                                    notes="runaway_without_retest",
                                )
                            )
                            wait_state = None

            needed = config.level_lookback_bars + config.persist_bars
            if (
                wait_state is None
                and len(history) >= needed
                and (bar_counter - last_episode_bar) >= config.cooldown_bars
            ):
                hist_list = list(history)
                pre_window = hist_list[-needed : -config.persist_bars]
                persist_window = hist_list[-config.persist_bars :]
                if all(
                    b.spot_available
                    and b.spot_high is not None
                    and b.spot_low is not None
                    and b.spot_close is not None
                    for b in (*pre_window, *persist_window)
                ):
                    pre_spot_high = max(b.spot_high for b in pre_window if b.spot_high is not None)
                    pre_spot_low = min(b.spot_low for b in pre_window if b.spot_low is not None)
                    pre_perp_high = max(b.perp_high for b in pre_window)
                    pre_perp_low = min(b.perp_low for b in pre_window)

                    long_break = all(
                        b.spot_close is not None
                        and b.spot_close > pre_spot_high
                        and b.perp_close > pre_perp_high
                        for b in persist_window
                    )
                    short_break = all(
                        b.spot_close is not None
                        and b.spot_close < pre_spot_low
                        and b.perp_close < pre_perp_low
                        for b in persist_window
                    )
                    direction = 1 if long_break else (-1 if short_break else 0)
                    atr = _compute_atr()
                    if direction in config.allowed_sides and atr is not None and atr > 0:
                        spot_lvl = pre_spot_high if direction == 1 else pre_spot_low
                        perp_lvl = pre_perp_high if direction == 1 else pre_perp_low
                        raw_stop = spot_lvl - direction * config.stop_atr_mult * atr
                        inv_px = spot_lvl - direction * config.invalidation_buffer_atr * atr
                        ep_id = f"btc_disc:{ctx.close_ms}:{'L' if direction > 0 else 'S'}"
                        last_episode_bar = bar_counter

                        if config.entry_mode == "FIRST_CONFIRM":
                            actions.extend(
                                _submit_entry(
                                    state,
                                    ctx,
                                    ep_id=ep_id,
                                    side=direction,
                                    origin_ms=ctx.close_ms,
                                    raw_stop=raw_stop,
                                    spot_level=spot_lvl,
                                )
                            )
                        else:
                            if state.quantity != 0 or state.orders:
                                opp_log.append(
                                    OpportunityLogEntry(
                                        episode_id=ep_id,
                                        study_id=study_id,
                                        policy_id=policy_id,
                                        direction=direction,
                                        origin_time_ms=ctx.close_ms,
                                        decision_time_ms=ctx.available_ms,
                                        disposition="DISPLACED_OCCUPIED",
                                        notes="occupied_at_discovery",
                                    )
                                )
                            else:
                                wait_state = _BtcRetestWait(
                                    episode_id=ep_id,
                                    direction=direction,
                                    origin_time_ms=ctx.close_ms,
                                    spot_level=spot_lvl,
                                    perp_level=perp_lvl,
                                    raw_stop_price=raw_stop,
                                    invalidation_price=inv_px,
                                    expires_at_bar=bar_counter + config.retest_window_bars,
                                )

            return tuple(actions)

        return policy, opp_log

    return factory


# ---------------------------------------------------------------------------
# Registered Selectable Variant Catalog (1-to-1 Grant Binding, P1-02)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RegisteredStudyVariant:
    """Immutable binding of one selectable S2 candidate identity to its exact config."""

    study_id: str
    candidate_id: str
    control_id: str
    instrument: str
    supported_frames: tuple[str, ...]
    eth_exit_variant: EthExitVariant | None
    min_leading_bars: int
    config: EthRecoveryConfig | BtcRetestConfig

    @property
    def config_digest(self) -> str:
        return digest(
            {
                "study_id": self.study_id,
                "candidate_id": self.candidate_id,
                "control_id": self.control_id,
                "instrument": self.instrument,
                "eth_exit_variant": self.eth_exit_variant,
                "config": self.config,
            }
        )


STUDY_VARIANT_CATALOG: Mapping[str, RegisteredStudyVariant] = MappingProxyType(
    {
        "R22_ETH_SPOT_ACCEPT_RECOVERY_V1": RegisteredStudyVariant(
            study_id=ETH_RECOVERY_STUDY_SPEC.study_id,
            candidate_id="R22_ETH_SPOT_ACCEPT_RECOVERY_V1",
            control_id=ETH_RECOVERY_STUDY_SPEC.control_id,
            instrument="ETHUSDT",
            supported_frames=("5m",),
            eth_exit_variant="FIXED_TARGET_EXPIRY",
            min_leading_bars=144,
            config=EthRecoveryConfig(
                require_spot_acceptance=True, exit_on_spot_acceptance_loss=False
            ),
        ),
        "R22_ETH_SPOT_ACCEPT_LOSS_EXIT_V1": RegisteredStudyVariant(
            study_id=ETH_RECOVERY_STUDY_SPEC.study_id,
            candidate_id="R22_ETH_SPOT_ACCEPT_LOSS_EXIT_V1",
            control_id=ETH_RECOVERY_STUDY_SPEC.control_id,
            instrument="ETHUSDT",
            supported_frames=("5m",),
            eth_exit_variant="SPOT_ACCEPTANCE_LOSS_EXIT",
            min_leading_bars=144,
            config=EthRecoveryConfig(
                require_spot_acceptance=True, exit_on_spot_acceptance_loss=True
            ),
        ),
        "R22_BTC_SPOT_RETEST_WAIT_V1": RegisteredStudyVariant(
            study_id=BTC_RETEST_STUDY_SPEC.study_id,
            candidate_id="R22_BTC_SPOT_RETEST_WAIT_V1",
            control_id=BTC_RETEST_STUDY_SPEC.control_id,
            instrument="BTCUSDT",
            supported_frames=("5m",),
            eth_exit_variant=None,
            min_leading_bars=36,
            config=BtcRetestConfig(entry_mode="WAIT_RETEST"),
        ),
    }
)


# ---------------------------------------------------------------------------
# Paired uncertainty suite runner & synthetic fixtures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PairedStudySuiteReport:
    """Complete paired scenario matrix (latency x cost x funding-order) for one S2 study."""

    identity: StudyIdentitySpec
    candidate_id: str
    quality: str
    provenance_tag: str
    capacity_budget_mode: CapacityBudgetMode
    intrabar_probe_order: IntrabarProbeOrder
    scenarios: tuple[StudyComparisonReport, ...]
    ranking_reversed_across_scenarios: bool
    mark_gap_windows_count: int
    spot_missing_bars_count: int
    off_grid_funding_collisions_count: int
    grant_binding: Mapping[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "study_id": self.identity.study_id,
            "instrument": self.identity.instrument,
            "generator_kind": self.identity.generator_kind,
            "candidate_id": self.candidate_id,
            "control_id": self.identity.control_id,
            "excluded_closed_identities": list(self.identity.excluded_closed_identities),
            "no_maker_fill_claim": self.identity.no_maker_fill_claim,
            "quality": self.quality,
            "provenance_tag": self.provenance_tag,
            "capacity_budget_mode": self.capacity_budget_mode,
            "intrabar_probe_order": self.intrabar_probe_order,
            "ranking_reversed_across_scenarios": self.ranking_reversed_across_scenarios,
            "mark_gap_windows_count": self.mark_gap_windows_count,
            "spot_missing_bars_count": self.spot_missing_bars_count,
            "off_grid_funding_collisions_count": self.off_grid_funding_collisions_count,
            "scenarios": [s.as_dict() for s in self.scenarios],
        }
        if self.grant_binding is not None:
            payload["grant_binding"] = dict(self.grant_binding)
        return payload


def run_eth_recovery_suite(
    bundle: BarReplayBundle,
    *,
    initial_cash: Decimal = DEFAULT_INITIAL_CASH,
    terms: Terms | None = None,
    candidate_id: str = ETH_RECOVERY_STUDY_SPEC.candidate_id,
    candidate_config: EthRecoveryConfig | None = None,
    control_config: EthRecoveryConfig | None = None,
    cost_specs: Sequence[ExecutionCostSpec] = (BASE_PROXY_COST, ADVERSE_PROXY_COST),
    scenarios: Sequence[Scenario] = ("PROTECTIVE_FIRST", "FUNDING_FIRST"),
    activation_latencies_ms: Sequence[int] | None = None,
    retain_steps: bool = True,
    grant_binding: Mapping[str, Any] | None = None,
) -> PairedStudySuiteReport:
    """Run paired ETH spot-supported recovery candidate vs perp-only control across scenarios."""
    eff_terms = terms or Terms(D("0.01"), D("0.001"), D("0.10"), D("0.05"), 1_000, 3_000)
    latencies = (
        tuple(activation_latencies_ms)
        if activation_latencies_ms is not None
        else (eff_terms.activation_ms,)
    )
    cand_cfg = candidate_config or EthRecoveryConfig(require_spot_acceptance=True)
    if not cand_cfg.require_spot_acceptance:
        raise ResearchError("ETH candidate must require independent spot acceptance")
    ctrl_cfg = control_config or EthRecoveryConfig(
        require_spot_acceptance=False,
        macro_bars=cand_cfg.macro_bars,
        macro_lookback=cand_cfg.macro_lookback,
        trend_min_return=cand_cfg.trend_min_return,
        pullback_bars=cand_cfg.pullback_bars,
        atr_blocks=cand_cfg.atr_blocks,
        pullback_min_atr=cand_cfg.pullback_min_atr,
        pullback_max_atr=cand_cfg.pullback_max_atr,
        accept_bars=cand_cfg.accept_bars,
        setup_expiry_bars=cand_cfg.setup_expiry_bars,
        spot_vol_lookback=cand_cfg.spot_vol_lookback,
        spot_vol_ratio_min=cand_cfg.spot_vol_ratio_min,
        stop_buffer_atr=cand_cfg.stop_buffer_atr,
        target_r=cand_cfg.target_r,
        max_hold_bars=cand_cfg.max_hold_bars,
        exit_on_spot_acceptance_loss=False,
        risk_fraction=cand_cfg.risk_fraction,
        max_leverage=cand_cfg.max_leverage,
        allowed_sides=cand_cfg.allowed_sides,
    )

    reports: list[StudyComparisonReport] = []
    for act_ms in latencies:
        run_terms = replace(eff_terms, activation_ms=act_ms)
        for cost_spec in cost_specs:
            for scenario in scenarios:
                cand_eval = evaluate_replay(
                    bundle,
                    make_eth_recovery_policy(
                        cand_cfg,
                        terms=run_terms,
                        cost_spec=cost_spec,
                        policy_id=candidate_id,
                    ),
                    study_id=ETH_RECOVERY_STUDY_SPEC.study_id,
                    policy_id=candidate_id,
                    initial_cash=initial_cash,
                    terms=run_terms,
                    cost_spec=cost_spec,
                    scenario=scenario,
                    retain_steps=retain_steps,
                )
                ctrl_eval = evaluate_replay(
                    bundle,
                    make_eth_recovery_policy(
                        ctrl_cfg,
                        terms=run_terms,
                        cost_spec=cost_spec,
                        policy_id=ETH_RECOVERY_STUDY_SPEC.control_id,
                    ),
                    study_id=ETH_RECOVERY_STUDY_SPEC.study_id,
                    policy_id=ETH_RECOVERY_STUDY_SPEC.control_id,
                    initial_cash=initial_cash,
                    terms=run_terms,
                    cost_spec=cost_spec,
                    scenario=scenario,
                    retain_steps=retain_steps,
                )
                reports.append(
                    compare_study_runs(
                        bundle,
                        study_id=ETH_RECOVERY_STUDY_SPEC.study_id,
                        candidate_eval=cand_eval,
                        control_eval=ctrl_eval,
                        initial_cash=initial_cash,
                        terms=run_terms,
                        cost_spec=cost_spec,
                        scenario=scenario,
                        include_passive_buy_hold=False,
                    )
                )

    return PairedStudySuiteReport(
        identity=ETH_RECOVERY_STUDY_SPEC,
        candidate_id=candidate_id,
        quality=bundle.quality,
        provenance_tag=bundle.provenance_tag,
        capacity_budget_mode=bundle.capacity_budget_mode,
        intrabar_probe_order=bundle.intrabar_probe_order,
        scenarios=tuple(reports),
        ranking_reversed_across_scenarios=detect_ranking_reversal(reports),
        mark_gap_windows_count=len(bundle.mark_gap_windows),
        spot_missing_bars_count=len(bundle.spot_missing_bar_close_ms),
        off_grid_funding_collisions_count=len(bundle.off_grid_funding_collision_times),
        grant_binding=grant_binding,
    )


def run_btc_retest_suite(
    bundle: BarReplayBundle,
    *,
    initial_cash: Decimal = DEFAULT_INITIAL_CASH,
    terms: Terms | None = None,
    candidate_id: str = BTC_RETEST_STUDY_SPEC.candidate_id,
    candidate_config: BtcRetestConfig | None = None,
    control_config: BtcRetestConfig | None = None,
    cost_specs: Sequence[ExecutionCostSpec] = (BASE_PROXY_COST, ADVERSE_PROXY_COST),
    scenarios: Sequence[Scenario] = ("PROTECTIVE_FIRST", "FUNDING_FIRST"),
    activation_latencies_ms: Sequence[int] | None = None,
    retain_steps: bool = True,
    grant_binding: Mapping[str, Any] | None = None,
) -> PairedStudySuiteReport:
    """Run paired BTC wait-for-retest candidate vs first-confirm control across scenarios."""
    eff_terms = terms or Terms(D("0.01"), D("0.001"), D("0.10"), D("0.05"), 1_000, 3_000)
    latencies = (
        tuple(activation_latencies_ms)
        if activation_latencies_ms is not None
        else (eff_terms.activation_ms,)
    )
    cand_cfg = candidate_config or BtcRetestConfig(entry_mode="WAIT_RETEST")
    if cand_cfg.entry_mode != "WAIT_RETEST":
        raise ResearchError("BTC candidate must use entry_mode='WAIT_RETEST'")
    ctrl_cfg = control_config or BtcRetestConfig(
        entry_mode="FIRST_CONFIRM",
        level_lookback_bars=cand_cfg.level_lookback_bars,
        atr_lookback_bars=cand_cfg.atr_lookback_bars,
        persist_bars=cand_cfg.persist_bars,
        retest_window_bars=cand_cfg.retest_window_bars,
        retest_zone_bps=cand_cfg.retest_zone_bps,
        invalidation_buffer_atr=cand_cfg.invalidation_buffer_atr,
        stop_atr_mult=cand_cfg.stop_atr_mult,
        target_r=cand_cfg.target_r,
        loss_accept_bars=cand_cfg.loss_accept_bars,
        max_hold_bars=cand_cfg.max_hold_bars,
        cooldown_bars=cand_cfg.cooldown_bars,
        risk_fraction=cand_cfg.risk_fraction,
        max_leverage=cand_cfg.max_leverage,
        allowed_sides=cand_cfg.allowed_sides,
    )

    reports: list[StudyComparisonReport] = []
    for act_ms in latencies:
        run_terms = replace(eff_terms, activation_ms=act_ms)
        for cost_spec in cost_specs:
            for scenario in scenarios:
                cand_eval = evaluate_replay(
                    bundle,
                    make_btc_retest_policy(
                        cand_cfg,
                        terms=run_terms,
                        cost_spec=cost_spec,
                        policy_id=candidate_id,
                    ),
                    study_id=BTC_RETEST_STUDY_SPEC.study_id,
                    policy_id=candidate_id,
                    initial_cash=initial_cash,
                    terms=run_terms,
                    cost_spec=cost_spec,
                    scenario=scenario,
                    retain_steps=retain_steps,
                )
                ctrl_eval = evaluate_replay(
                    bundle,
                    make_btc_retest_policy(
                        ctrl_cfg,
                        terms=run_terms,
                        cost_spec=cost_spec,
                        policy_id=BTC_RETEST_STUDY_SPEC.control_id,
                    ),
                    study_id=BTC_RETEST_STUDY_SPEC.study_id,
                    policy_id=BTC_RETEST_STUDY_SPEC.control_id,
                    initial_cash=initial_cash,
                    terms=run_terms,
                    cost_spec=cost_spec,
                    scenario=scenario,
                    retain_steps=retain_steps,
                )
                reports.append(
                    compare_study_runs(
                        bundle,
                        study_id=BTC_RETEST_STUDY_SPEC.study_id,
                        candidate_eval=cand_eval,
                        control_eval=ctrl_eval,
                        initial_cash=initial_cash,
                        terms=run_terms,
                        cost_spec=cost_spec,
                        scenario=scenario,
                        include_passive_buy_hold=True,
                    )
                )

    return PairedStudySuiteReport(
        identity=BTC_RETEST_STUDY_SPEC,
        candidate_id=candidate_id,
        quality=bundle.quality,
        provenance_tag=bundle.provenance_tag,
        capacity_budget_mode=bundle.capacity_budget_mode,
        intrabar_probe_order=bundle.intrabar_probe_order,
        scenarios=tuple(reports),
        ranking_reversed_across_scenarios=detect_ranking_reversal(reports),
        mark_gap_windows_count=len(bundle.mark_gap_windows),
        spot_missing_bars_count=len(bundle.spot_missing_bar_close_ms),
        off_grid_funding_collisions_count=len(bundle.off_grid_funding_collision_times),
        grant_binding=grant_binding,
    )


# ---------------------------------------------------------------------------
# Deterministic synthetic fixtures exercising full independent S2 paths
# ---------------------------------------------------------------------------


def _make_ohlc_row(
    open_ms: int,
    width_ms: int,
    o: float,
    h: float,
    lo: float,
    c: float,
    vol: float = 500.0,
    *,
    preserve_exact: bool = False,
) -> dict[str, Any]:
    return {
        "open_ms": open_ms,
        "close_ms": open_ms + width_ms,
        "available_ms": open_ms + width_ms,
        "open": o if preserve_exact else round(o, 2),
        "high": h if preserve_exact else round(h, 2),
        "low": lo if preserve_exact else round(lo, 2),
        "close": c if preserve_exact else round(c, 2),
        "volume": vol,
        "quote_volume": round(vol * c, 2),
    }


def build_synthetic_eth_recovery_fixture(
    *,
    base_start_ms: int = DEV_START_MS + 30 * 24 * HOUR,
    observation_lag_ms: int = 0,
    bar_execution_mode: BarExecutionMode = "NEXT_OPEN_OR_CLOSE",
) -> tuple[BarReplayBundle, EthRecoveryConfig, Terms]:
    """Deterministic ETH 5m synthetic fixture with non-grid marks, 3 episodes, funding & spot halt."""
    frame = "5m"
    w = FRAME_MS[frame]
    cfg = EthRecoveryConfig(
        require_spot_acceptance=True,
        macro_bars=8,
        macro_lookback=3,
        trend_min_return=D("0.01"),
        pullback_bars=4,
        atr_blocks=3,
        pullback_min_atr=D("0.40"),
        pullback_max_atr=D("2.50"),
        accept_bars=2,
        setup_expiry_bars=6,
        spot_vol_lookback=6,
        spot_vol_ratio_min=D("0.90"),
        stop_buffer_atr=D("0.30"),
        target_r=D("2.0"),
        max_hold_bars=24,
        risk_fraction=D("0.01"),
    )
    terms = Terms(D("0.01"), D("0.001"), D("0.10"), D("0.05"), 1_000, 3_000)

    perp_rows: list[dict[str, Any]] = []
    mark_rows: list[dict[str, Any]] = []
    spot_rows: list[dict[str, Any]] = []

    def add_bar(
        idx: int,
        po: float,
        ph: float,
        pl: float,
        pc: float,
        *,
        so: float | None = None,
        sh: float | None = None,
        sl: float | None = None,
        sc: float | None = None,
        spot_present: bool = True,
        spot_vol: float = 500.0,
        mark_low_override: float | None = None,
    ) -> None:
        om = base_start_ms + idx * w
        perp_rows.append(_make_ohlc_row(om, w, po, ph, pl, pc, vol=600.0))
        # Exercise realistic off-order-grid mark precision (sub-cent decimals preserved!).
        ml = pl if mark_low_override is None else mark_low_override
        mark_rows.append(
            _make_ohlc_row(
                om,
                w,
                po + 0.0009814,
                ph + 0.00040132,
                ml + 0.00012345,
                pc + 0.00065432,
                vol=600.0,
                preserve_exact=True,
            )
        )
        if spot_present:
            spot_rows.append(
                _make_ohlc_row(
                    om,
                    w,
                    po if so is None else so,
                    ph if sh is None else sh,
                    pl if sl is None else sl,
                    pc if sc is None else sc,
                    vol=spot_vol,
                )
            )

    px = 2000.0
    for i in range(24):
        nxt = px + 5.0
        add_bar(i, px, nxt + 2.0, px - 2.0, nxt)
        px = nxt

    eval_start_ms = base_start_ms + 24 * w

    pb1 = [
        (2120, 2122, 2112, 2114),
        (2114, 2115, 2106, 2108),
        (2108, 2109, 2100, 2102),
        (2102, 2103, 2094, 2096),
    ]
    for j, (o, h, lo, c) in enumerate(pb1):
        add_bar(24 + j, o, h, lo, c)

    add_bar(28, 2096, 2130, 2096, 2126, spot_vol=700.0)
    add_bar(29, 2126, 2136, 2124, 2132, spot_vol=750.0)

    rally = [
        (2132, 2145, 2130, 2142),
        (2142, 2165, 2140, 2160),
        (2160, 2190, 2158, 2185),
        (2185, 2220, 2182, 2215),
        (2215, 2225, 2210, 2220),
        (2220, 2228, 2215, 2224),
    ]
    for j, (o, h, lo, c) in enumerate(rally):
        add_bar(30 + j, o, h, lo, c)

    pb2 = [
        (2224, 2226, 2214, 2216),
        (2216, 2218, 2206, 2208),
        (2208, 2210, 2200, 2202),
        (2202, 2204, 2194, 2196),
    ]
    for j, (o, h, lo, c) in enumerate(pb2):
        add_bar(36 + j, o, h, lo, c)

    add_bar(40, 2196, 2232, 2196, 2228, so=2196, sh=2218, sl=2195, sc=2214, spot_vol=400.0)
    add_bar(41, 2228, 2235, 2225, 2232, so=2214, sh=2220, sl=2210, sc=2216, spot_vol=400.0)

    crash = [
        (2232, 2234, 2210, 2214),
        (2214, 2215, 2165, 2180),
        (2180, 2195, 2175, 2192),
        (2192, 2208, 2190, 2205),
        (2205, 2220, 2204, 2218),
        (2218, 2230, 2216, 2228),
    ]
    for j, (o, h, lo, c) in enumerate(crash):
        add_bar(42 + j, o, h, lo, c, so=o - 6, sh=h - 6, sl=lo - 6, sc=c - 6)

    pb3 = [
        (2228, 2230, 2218, 2220),
        (2220, 2222, 2212, 2214),
        (2214, 2216, 2206, 2208),
        (2208, 2210, 2198, 2200),
    ]
    for j, (o, h, lo, c) in enumerate(pb3):
        add_bar(48 + j, o, h, lo, c)

    add_bar(52, 2200, 2236, 2200, 2232, spot_present=False)
    add_bar(53, 2232, 2240, 2230, 2236, spot_present=False)
    add_bar(54, 2236, 2242, 2232, 2238, spot_present=False)
    add_bar(55, 2238, 2244, 2234, 2240, spot_present=True)
    add_bar(56, 2240, 2246, 2236, 2242, spot_present=True)
    add_bar(57, 2242, 2248, 2238, 2244, spot_present=True)

    total_bars = 58
    end_ms = base_start_ms + (total_bars + 1) * w

    funding_df = pd.DataFrame(
        [
            {
                "funding_time_ms": base_start_ms + 31 * w + 5,
                "funding_rate": 0.0005,
                "interval_hours": 8,
            },
            {
                "funding_time_ms": base_start_ms + 43 * w + 7,
                "funding_rate": 0.0010,
                "interval_hours": 8,
            },
        ]
    )

    perp_df = preslice_memory_frame(
        pd.DataFrame(perp_rows), time_col="open_ms", start_ms=base_start_ms, end_ms=end_ms
    )
    mark_df = preslice_memory_frame(
        pd.DataFrame(mark_rows), time_col="open_ms", start_ms=base_start_ms, end_ms=end_ms
    )
    spot_df = preslice_memory_frame(
        pd.DataFrame(spot_rows), time_col="open_ms", start_ms=base_start_ms, end_ms=end_ms
    )

    perp_s = project_memory_stream(
        perp_df,
        instrument="ETHUSDT",
        dataset="klines",
        frame=frame,
        start_ms=base_start_ms,
        end_ms=end_ms,
    )
    mark_s = project_memory_stream(
        mark_df,
        instrument="ETHUSDT",
        dataset="mark_klines",
        frame=frame,
        start_ms=base_start_ms,
        end_ms=end_ms,
    )
    spot_s = project_memory_stream(
        spot_df,
        instrument="ETHUSDT",
        dataset="klines",
        frame=frame,
        market_type="spot",
        start_ms=base_start_ms,
        end_ms=end_ms,
    )
    fund_s = project_memory_stream(
        funding_df,
        instrument="ETHUSDT",
        dataset="funding",
        frame="settlement",
        start_ms=base_start_ms,
        end_ms=end_ms,
    )

    bundle = build_bar_replay_bundle(
        perp_stream=perp_s,
        mark_stream=mark_s,
        spot_stream=spot_s,
        funding_stream=fund_s,
        eval_start_ms=eval_start_ms,
        eval_end_ms=end_ms,
        terms=terms,
        bar_execution_mode=bar_execution_mode,
        observation_lag_ms=observation_lag_ms,
    )
    return bundle, cfg, terms


def build_synthetic_btc_retest_fixture(
    *,
    base_start_ms: int = DEV_START_MS + 60 * 24 * HOUR,
    observation_lag_ms: int = 0,
    bar_execution_mode: BarExecutionMode = "NEXT_OPEN_OR_CLOSE",
) -> tuple[BarReplayBundle, BtcRetestConfig, Terms]:
    """Deterministic BTC 5m synthetic fixture preserving 0.01-grid perp & non-grid mark prices."""
    frame = "5m"
    w = FRAME_MS[frame]
    cfg = BtcRetestConfig(
        entry_mode="WAIT_RETEST",
        level_lookback_bars=8,
        atr_lookback_bars=6,
        persist_bars=2,
        retest_window_bars=5,
        retest_zone_bps=D("25.0"),
        invalidation_buffer_atr=D("0.35"),
        stop_atr_mult=D("1.0"),
        target_r=D("2.0"),
        loss_accept_bars=2,
        max_hold_bars=24,
        cooldown_bars=6,
        risk_fraction=D("0.01"),
    )
    terms = Terms(D("0.01"), D("0.001"), D("0.10"), D("0.05"), 1_000, 3_000)

    perp_rows: list[dict[str, Any]] = []
    mark_rows: list[dict[str, Any]] = []
    spot_rows: list[dict[str, Any]] = []

    def add_bar(idx: int, o: float, h: float, lo: float, c: float) -> None:
        om = base_start_ms + idx * w
        perp_rows.append(_make_ohlc_row(om, w, o, h, lo, c, vol=200.0))
        mark_rows.append(
            _make_ohlc_row(
                om,
                w,
                o + 0.00098118,
                h + 0.00074317,
                lo + 0.00010352,
                c + 0.00074746,
                vol=200.0,
                preserve_exact=True,
            )
        )
        spot_rows.append(_make_ohlc_row(om, w, o, h, lo, c, vol=250.0))

    for i in range(10):
        base = 39880.05 + (i % 3) * 30.0
        add_bar(i, base, 40000.05, 39800.05, base + 20.0)

    eval_start_ms = base_start_ms + 10 * w

    add_bar(10, 39950.05, 40220.05, 39940.05, 40180.05)
    add_bar(11, 40180.05, 40350.05, 40150.05, 40320.05)
    add_bar(12, 40320.05, 40330.05, 40040.05, 40150.05)
    for j, (o, h, lo, c) in enumerate(
        [
            (40150.05, 40500.05, 40120.05, 40480.05),
            (40480.05, 40900.05, 40450.05, 40880.05),
            (40880.05, 41350.05, 40860.05, 41320.05),
            (41320.05, 41500.05, 41250.05, 41400.05),
            (41400.05, 41450.05, 41250.05, 41350.05),
            (41350.05, 41450.05, 41250.05, 41380.05),
        ]
    ):
        add_bar(13 + j, o, h, lo, c)

    for j in range(8):
        b = 41320.05 + (j % 2) * 60.0
        add_bar(19 + j, b, 41500.05, 41250.05, b + 30.0)

    add_bar(27, 41420.05, 41720.05, 41410.05, 41680.05)
    add_bar(28, 41680.05, 41950.05, 41660.05, 41920.05)
    for j, (o, h, lo, c) in enumerate(
        [
            (41920.05, 42200.05, 41900.05, 42180.05),
            (42180.05, 42500.05, 42150.05, 42460.05),
            (42460.05, 42850.05, 42420.05, 42820.05),
            (42820.05, 43250.05, 42800.05, 43200.05),
            (43200.05, 43300.05, 43050.05, 43150.05),
            (43150.05, 43280.05, 43020.05, 43120.05),
            (43120.05, 43250.05, 43000.05, 43100.05),
        ]
    ):
        add_bar(29 + j, o, h, lo, c)

    for j in range(8):
        b = 43080.05 + (j % 2) * 70.0
        add_bar(36 + j, b, 43300.05, 43000.05, b + 30.0)

    add_bar(44, 43220.05, 43520.05, 43210.05, 43480.05)
    add_bar(45, 43480.05, 43620.05, 43440.05, 43580.05)
    add_bar(46, 43580.05, 43610.05, 43490.05, 43540.05)
    add_bar(47, 43540.05, 43550.05, 42650.05, 42780.05)
    add_bar(48, 42780.05, 42900.05, 42720.05, 42850.05)
    add_bar(49, 42850.05, 42950.05, 42800.05, 42900.05)

    total_bars = 50
    end_ms = base_start_ms + (total_bars + 1) * w

    funding_df = pd.DataFrame(
        [
            {
                "funding_time_ms": base_start_ms + 14 * w + 5,
                "funding_rate": 0.0004,
                "interval_hours": 8,
            },
            {
                "funding_time_ms": base_start_ms + 47 * w + 9,
                "funding_rate": 0.0012,
                "interval_hours": 8,
            },
        ]
    )

    perp_df = preslice_memory_frame(
        pd.DataFrame(perp_rows), time_col="open_ms", start_ms=base_start_ms, end_ms=end_ms
    )
    mark_df = preslice_memory_frame(
        pd.DataFrame(mark_rows), time_col="open_ms", start_ms=base_start_ms, end_ms=end_ms
    )
    spot_df = preslice_memory_frame(
        pd.DataFrame(spot_rows), time_col="open_ms", start_ms=base_start_ms, end_ms=end_ms
    )

    perp_s = project_memory_stream(
        perp_df,
        instrument="BTCUSDT",
        dataset="klines",
        frame=frame,
        start_ms=base_start_ms,
        end_ms=end_ms,
    )
    mark_s = project_memory_stream(
        mark_df,
        instrument="BTCUSDT",
        dataset="mark_klines",
        frame=frame,
        start_ms=base_start_ms,
        end_ms=end_ms,
    )
    spot_s = project_memory_stream(
        spot_df,
        instrument="BTCUSDT",
        dataset="klines",
        frame=frame,
        market_type="spot",
        start_ms=base_start_ms,
        end_ms=end_ms,
    )
    fund_s = project_memory_stream(
        funding_df,
        instrument="BTCUSDT",
        dataset="funding",
        frame="settlement",
        start_ms=base_start_ms,
        end_ms=end_ms,
    )

    bundle = build_bar_replay_bundle(
        perp_stream=perp_s,
        mark_stream=mark_s,
        spot_stream=spot_s,
        funding_stream=fund_s,
        eval_start_ms=eval_start_ms,
        eval_end_ms=end_ms,
        terms=terms,
        bar_execution_mode=bar_execution_mode,
        observation_lag_ms=observation_lag_ms,
    )
    return bundle, cfg, terms


# ---------------------------------------------------------------------------
# Strict Owner-Authorized DEV Grant Contract & Entrypoint (P1-02)
# ---------------------------------------------------------------------------

_REQUIRED_GRANT_JSON_KEYS: frozenset[str] = frozenset(
    {
        "grant_id",
        "run_id",
        "study_id",
        "candidate_id",
        "control_id",
        "instrument",
        "frame",
        "eval_start_ms",
        "eval_end_ms",
        "leading_bars",
        "data03_manifest_path",
        "expected_data03_manifest_sha256",
        "activation_latency_ms_list",
        "cost_scenario_names",
        "funding_scenarios",
        "bar_execution_mode",
        "capacity_budget_mode",
        "intrabar_probe_order",
        "eth_exit_variant",
        "dev_trial_count_increment",
        "initial_cash",
        "term_basis",
        "cutoff_ms",
        "expected_implementation_sha256",
        "expected_contract_sha256",
    }
)


def compute_grant_contract_sha256(raw: Mapping[str, Any]) -> str:
    """Compute canonical ``contract_sha256`` over all grant fields excluding ``expected_contract_sha256``."""
    cid = raw["candidate_id"]
    if cid not in STUDY_VARIANT_CATALOG:
        raise ResearchError(f"Unregistered candidate_id {cid!r}")
    variant = STUDY_VARIANT_CATALOG[cid]
    impl_map = raw["expected_implementation_sha256"]
    if not isinstance(impl_map, Mapping):
        raise ResearchError("expected_implementation_sha256 must be a mapping")
    return digest(
        {
            "grant_id": raw["grant_id"],
            "run_id": raw["run_id"],
            "study_id": raw["study_id"],
            "candidate_id": cid,
            "control_id": raw["control_id"],
            "config_digest": variant.config_digest,
            "instrument": raw["instrument"],
            "frame": raw["frame"],
            "eval_start_ms": raw["eval_start_ms"],
            "eval_end_ms": raw["eval_end_ms"],
            "leading_bars": raw["leading_bars"],
            "data03_manifest_path": str(raw["data03_manifest_path"]),
            "expected_data03_manifest_sha256": raw["expected_data03_manifest_sha256"],
            "activation_latency_ms_list": list(raw["activation_latency_ms_list"]),
            "cost_scenario_names": list(raw["cost_scenario_names"]),
            "funding_scenarios": list(raw["funding_scenarios"]),
            "bar_execution_mode": raw["bar_execution_mode"],
            "capacity_budget_mode": raw["capacity_budget_mode"],
            "intrabar_probe_order": raw["intrabar_probe_order"],
            "eth_exit_variant": raw["eth_exit_variant"],
            "dev_trial_count_increment": raw["dev_trial_count_increment"],
            "initial_cash": str(D(str(raw["initial_cash"]))),
            "term_basis": raw["term_basis"],
            "cutoff_ms": raw["cutoff_ms"],
            "expected_implementation_sha256": {
                k: str(impl_map[k]) for k in REQUIRED_IMPLEMENTATION_FILES if k in impl_map
            },
        }
    )


@dataclass(frozen=True)
class DevGrantContract:
    """Explicit, zero-fallback Owner-authorized DEV study execution grant (P1-02).

    Every selectable policy identity, exit variant, compulsory latency/cost/funding
    matrix, execution/capacity mode, calendar, data pin, implementation module hash
    closure, canonical contract seal, trial counting increment, and single-use run
    identity is strictly validated and verified fail-closed BEFORE any data access.
    """

    grant_id: str
    run_id: str
    study_id: str
    candidate_id: str
    control_id: str
    instrument: str
    frame: str
    eval_start_ms: int
    eval_end_ms: int
    leading_bars: int
    data03_manifest_path: Path
    expected_data03_manifest_sha256: str
    activation_latency_ms_list: tuple[int, ...]
    cost_scenario_names: tuple[str, ...]
    funding_scenarios: tuple[Scenario, ...]
    bar_execution_mode: BarExecutionMode
    capacity_budget_mode: CapacityBudgetMode
    intrabar_probe_order: IntrabarProbeOrder
    eth_exit_variant: EthExitVariant | None
    dev_trial_count_increment: int
    initial_cash: Decimal
    term_basis: TermBasis
    cutoff_ms: int
    expected_implementation_sha256: Mapping[str, str]
    expected_contract_sha256: str

    def __post_init__(self) -> None:
        if not isinstance(self.grant_id, str) or not self.grant_id.strip():
            raise ResearchError("DevGrantContract requires non-empty grant_id")
        if not isinstance(self.run_id, str) or not self.run_id.strip():
            raise ResearchError("DevGrantContract requires non-empty single-use run_id")
        if self.candidate_id not in STUDY_VARIANT_CATALOG:
            raise ResearchError(
                f"Unregistered candidate_id {self.candidate_id!r}; "
                f"allowed={sorted(STUDY_VARIANT_CATALOG)}"
            )
        variant = STUDY_VARIANT_CATALOG[self.candidate_id]
        if self.study_id != variant.study_id:
            raise ResearchError(
                f"study_id {self.study_id!r} mismatches candidate {self.candidate_id!r} "
                f"(expected {variant.study_id!r})"
            )
        if self.control_id != variant.control_id:
            raise ResearchError(
                f"control_id {self.control_id!r} mismatches candidate {self.candidate_id!r} "
                f"(expected {variant.control_id!r})"
            )
        if self.instrument != variant.instrument:
            raise ResearchError(
                f"instrument {self.instrument!r} mismatches study {self.study_id!r} "
                f"(expected {variant.instrument!r})"
            )
        if self.frame not in variant.supported_frames:
            raise ResearchError(
                f"Unsupported frame {self.frame!r} for {self.study_id}; "
                f"allowed={variant.supported_frames}"
            )
        if self.eth_exit_variant != variant.eth_exit_variant:
            raise ResearchError(
                f"eth_exit_variant {self.eth_exit_variant!r} contradicts candidate "
                f"{self.candidate_id!r} (expected {variant.eth_exit_variant!r})"
            )
        if type(self.leading_bars) is not int or self.leading_bars < variant.min_leading_bars:
            raise ResearchError(
                f"leading_bars ({self.leading_bars}) below required minimum "
                f"({variant.min_leading_bars}) for {self.candidate_id}"
            )
        if self.cutoff_ms > DEV_CUTOFF_MS:
            raise ResearchError(f"cutoff_ms ({self.cutoff_ms}) exceeds sealed DEV_CUTOFF_MS")
        resolve_source_windows(
            eval_start_ms=self.eval_start_ms,
            eval_end_ms=self.eval_end_ms,
            frame=self.frame,
            leading_bars=self.leading_bars,
            cutoff_ms=self.cutoff_ms,
        )
        digest_text(self.expected_data03_manifest_sha256)

        if (
            not self.activation_latency_ms_list
            or len(set(self.activation_latency_ms_list)) != len(self.activation_latency_ms_list)
            or any(type(x) is not int for x in self.activation_latency_ms_list)
            or set(self.activation_latency_ms_list) != COMPULSORY_ACTIVATION_LATENCIES_MS
        ):
            raise ResearchError(
                "Grant must bind all compulsory activation latencies "
                f"{sorted(COMPULSORY_ACTIVATION_LATENCIES_MS)}; "
                f"got {list(self.activation_latency_ms_list)!r}"
            )

        if not self.cost_scenario_names or len(set(self.cost_scenario_names)) != len(
            self.cost_scenario_names
        ):
            raise ResearchError("cost_scenario_names must be non-empty and unique")
        for cname in self.cost_scenario_names:
            if cname not in COST_SCENARIO_CATALOG:
                raise ResearchError(
                    f"Unknown cost scenario {cname!r}; allowed={sorted(COST_SCENARIO_CATALOG)}"
                )
        if not COMPULSORY_COST_SCENARIOS.issubset(self.cost_scenario_names):
            raise ResearchError(
                f"Grant must bind all compulsory cost scenarios {sorted(COMPULSORY_COST_SCENARIOS)}"
            )

        if (
            len(set(self.funding_scenarios)) != len(self.funding_scenarios)
            or set(self.funding_scenarios) != COMPULSORY_FUNDING_SCENARIOS
        ):
            raise ResearchError(
                "Grant must bind both compulsory funding paths: PROTECTIVE_FIRST and FUNDING_FIRST"
            )

        if self.bar_execution_mode != "NEXT_OPEN_OR_CLOSE":
            raise ResearchError(
                "DevGrantContract authorizes bar_execution_mode='NEXT_OPEN_OR_CLOSE' only; "
                f"got {self.bar_execution_mode!r}"
            )
        if self.capacity_budget_mode != "SHARED_CONSERVATIVE_BAR_BUDGET":
            raise ResearchError(f"Unsupported capacity_budget_mode: {self.capacity_budget_mode!r}")
        if self.intrabar_probe_order not in ("LOW_THEN_HIGH", "HIGH_THEN_LOW"):
            raise ResearchError(f"Unsupported intrabar_probe_order: {self.intrabar_probe_order!r}")
        if type(self.dev_trial_count_increment) is not int or self.dev_trial_count_increment != 1:
            raise ResearchError(
                "Single-candidate DevGrantContract requires dev_trial_count_increment == 1"
            )
        if not isinstance(self.initial_cash, Decimal) or self.initial_cash <= 0:
            raise ResearchError("initial_cash must be a positive Decimal")
        if self.term_basis not in ("PROXY_ASSUMPTION", "VERIFIED_EXCHANGE_SPEC"):
            raise ResearchError(f"Unsupported term_basis: {self.term_basis!r}")

        if not isinstance(self.expected_implementation_sha256, Mapping):
            raise ResearchError("expected_implementation_sha256 must be a mapping")
        req_files = frozenset(REQUIRED_IMPLEMENTATION_FILES)
        got_files = frozenset(self.expected_implementation_sha256.keys())
        if got_files != req_files:
            raise ResearchError(
                f"expected_implementation_sha256 keys mismatch: "
                f"missing={sorted(req_files - got_files)}, extra={sorted(got_files - req_files)}"
            )
        frozen_impl: dict[str, str] = {}
        for fname in REQUIRED_IMPLEMENTATION_FILES:
            frozen_impl[fname] = digest_text(self.expected_implementation_sha256[fname])
        object.__setattr__(self, "expected_implementation_sha256", MappingProxyType(frozen_impl))
        digest_text(self.expected_contract_sha256)

        # Fail-closed verification BEFORE any data access: verify implementation code pin
        # and canonical contract seal.
        self.verify_implementation_and_contract()

    @property
    def variant(self) -> RegisteredStudyVariant:
        return STUDY_VARIANT_CATALOG[self.candidate_id]

    @property
    def contract_sha256(self) -> str:
        return digest(
            {
                "grant_id": self.grant_id,
                "run_id": self.run_id,
                "study_id": self.study_id,
                "candidate_id": self.candidate_id,
                "control_id": self.control_id,
                "config_digest": self.variant.config_digest,
                "instrument": self.instrument,
                "frame": self.frame,
                "eval_start_ms": self.eval_start_ms,
                "eval_end_ms": self.eval_end_ms,
                "leading_bars": self.leading_bars,
                "data03_manifest_path": str(self.data03_manifest_path),
                "expected_data03_manifest_sha256": self.expected_data03_manifest_sha256,
                "activation_latency_ms_list": list(self.activation_latency_ms_list),
                "cost_scenario_names": list(self.cost_scenario_names),
                "funding_scenarios": list(self.funding_scenarios),
                "bar_execution_mode": self.bar_execution_mode,
                "capacity_budget_mode": self.capacity_budget_mode,
                "intrabar_probe_order": self.intrabar_probe_order,
                "eth_exit_variant": self.eth_exit_variant,
                "dev_trial_count_increment": self.dev_trial_count_increment,
                "initial_cash": str(self.initial_cash),
                "term_basis": self.term_basis,
                "cutoff_ms": self.cutoff_ms,
                "expected_implementation_sha256": {
                    k: self.expected_implementation_sha256[k] for k in REQUIRED_IMPLEMENTATION_FILES
                },
            }
        )

    def verify_implementation_and_contract(self) -> None:
        """Fail-closed check of all 5 material module hashes and canonical contract seal."""
        actual_impl = current_implementation_sha256()
        for fname in REQUIRED_IMPLEMENTATION_FILES:
            expected_h = self.expected_implementation_sha256[fname]
            actual_h = actual_impl[fname]
            if actual_h != expected_h:
                raise ResearchError(
                    f"Implementation SHA-256 drift for {fname}: "
                    f"expected {expected_h}, got {actual_h}"
                )
        computed = self.contract_sha256
        if self.expected_contract_sha256 != computed:
            raise ResearchError(
                f"expected_contract_sha256 mismatch: "
                f"expected {self.expected_contract_sha256}, computed {computed}"
            )

    def binding_record(self) -> dict[str, Any]:
        return {
            "grant_id": self.grant_id,
            "run_id": self.run_id,
            "study_id": self.study_id,
            "candidate_id": self.candidate_id,
            "control_id": self.control_id,
            "config_digest": self.variant.config_digest,
            "expected_implementation_sha256": dict(self.expected_implementation_sha256),
            "expected_contract_sha256": self.expected_contract_sha256,
            "contract_sha256": self.contract_sha256,
            "instrument": self.instrument,
            "frame": self.frame,
            "eval_start_ms": self.eval_start_ms,
            "eval_end_ms": self.eval_end_ms,
            "leading_bars": self.leading_bars,
            "cutoff_ms": self.cutoff_ms,
            "expected_data03_manifest_sha256": self.expected_data03_manifest_sha256,
            "activation_latency_ms_list": list(self.activation_latency_ms_list),
            "cost_scenario_names": list(self.cost_scenario_names),
            "funding_scenarios": list(self.funding_scenarios),
            "bar_execution_mode": self.bar_execution_mode,
            "capacity_budget_mode": self.capacity_budget_mode,
            "intrabar_probe_order": self.intrabar_probe_order,
            "eth_exit_variant": self.eth_exit_variant,
            "dev_trial_count_increment": self.dev_trial_count_increment,
            "initial_cash": str(self.initial_cash),
            "term_basis": self.term_basis,
            "total_paired_scenarios": (
                len(self.activation_latency_ms_list)
                * len(self.cost_scenario_names)
                * len(self.funding_scenarios)
            ),
        }


def parse_dev_grant_json(raw: Mapping[str, Any]) -> DevGrantContract:
    """Parse and strictly validate a DEV grant JSON payload with zero silent fallbacks."""
    if not isinstance(raw, Mapping):
        raise ResearchError("DEV grant payload must be a JSON object")
    keys = frozenset(raw.keys())
    missing = sorted(_REQUIRED_GRANT_JSON_KEYS - keys)
    extra = sorted(keys - _REQUIRED_GRANT_JSON_KEYS)
    if missing:
        raise ResearchError(f"DEV grant missing required fields: {missing}")
    if extra:
        raise ResearchError(f"DEV grant contains unknown fields: {extra}")

    act_raw = raw["activation_latency_ms_list"]
    cost_raw = raw["cost_scenario_names"]
    fund_raw = raw["funding_scenarios"]
    impl_raw = raw["expected_implementation_sha256"]
    if (
        not isinstance(act_raw, list)
        or not isinstance(cost_raw, list)
        or not isinstance(fund_raw, list)
    ):
        raise ResearchError(
            "activation_latency_ms_list, cost_scenario_names, and funding_scenarios must be lists"
        )
    if not isinstance(impl_raw, Mapping):
        raise ResearchError("expected_implementation_sha256 must be a JSON object")

    return DevGrantContract(
        grant_id=raw["grant_id"],
        run_id=raw["run_id"],
        study_id=raw["study_id"],
        candidate_id=raw["candidate_id"],
        control_id=raw["control_id"],
        instrument=raw["instrument"],
        frame=raw["frame"],
        eval_start_ms=raw["eval_start_ms"],
        eval_end_ms=raw["eval_end_ms"],
        leading_bars=raw["leading_bars"],
        data03_manifest_path=Path(str(raw["data03_manifest_path"])),
        expected_data03_manifest_sha256=raw["expected_data03_manifest_sha256"],
        activation_latency_ms_list=tuple(act_raw),
        cost_scenario_names=tuple(cost_raw),
        funding_scenarios=tuple(fund_raw),
        bar_execution_mode=raw["bar_execution_mode"],
        capacity_budget_mode=raw["capacity_budget_mode"],
        intrabar_probe_order=raw["intrabar_probe_order"],
        eth_exit_variant=raw["eth_exit_variant"],
        dev_trial_count_increment=raw["dev_trial_count_increment"],
        initial_cash=D(str(raw["initial_cash"])),
        term_basis=raw["term_basis"],
        cutoff_ms=raw["cutoff_ms"],
        expected_implementation_sha256=impl_raw,
        expected_contract_sha256=raw["expected_contract_sha256"],
    )


def load_dev_study_bundle(
    grant: DevGrantContract,
    *,
    terms: Terms,
    allow_dev_outcome_run: bool = False,
    observation_lag_ms: int = 0,
) -> BarReplayBundle:
    """Build a certified-DEV replay bundle strictly under an explicit Owner DEV grant.

    Verifies ``allow_dev_outcome_run=True`` AND re-verifies implementation hashes and
    contract seal fail-closed BEFORE any manifest or Parquet read.
    """
    if not allow_dev_outcome_run:
        raise ResearchError(
            "Outcome-bearing DEV execution is locked: pass allow_dev_outcome_run=True with an "
            "explicit Owner-authorized DevGrantContract"
        )
    grant.verify_implementation_and_contract()
    win = resolve_source_windows(
        eval_start_ms=grant.eval_start_ms,
        eval_end_ms=grant.eval_end_ms,
        frame=grant.frame,
        leading_bars=grant.leading_bars,
        cutoff_ms=grant.cutoff_ms,
    )
    perp_s: ProjectedStream = project_data03_stream(
        grant.data03_manifest_path,
        symbol=grant.instrument,
        dataset="klines",
        frame=grant.frame,
        market_type="perp",
        start_ms=win.data03_start_ms,
        end_ms=win.data03_end_ms,
        expected_manifest_sha256=grant.expected_data03_manifest_sha256,
        cutoff_ms=grant.cutoff_ms,
    )
    mark_s: ProjectedStream = project_data03_stream(
        grant.data03_manifest_path,
        symbol=grant.instrument,
        dataset="mark_klines",
        frame=grant.frame,
        market_type="perp",
        start_ms=win.data03_start_ms,
        end_ms=win.data03_end_ms,
        expected_manifest_sha256=grant.expected_data03_manifest_sha256,
        cutoff_ms=grant.cutoff_ms,
    )
    spot_s: ProjectedStream = project_data03_stream(
        grant.data03_manifest_path,
        symbol=grant.instrument,
        dataset="klines",
        frame=grant.frame,
        market_type="spot",
        start_ms=win.data03_start_ms,
        end_ms=win.data03_end_ms,
        expected_manifest_sha256=grant.expected_data03_manifest_sha256,
        cutoff_ms=grant.cutoff_ms,
    )
    fund_s: ProjectedStream = project_data03_stream(
        grant.data03_manifest_path,
        symbol=grant.instrument,
        dataset="funding",
        frame="settlement",
        market_type="perp",
        start_ms=win.data03_start_ms,
        end_ms=win.data03_end_ms,
        expected_manifest_sha256=grant.expected_data03_manifest_sha256,
        cutoff_ms=grant.cutoff_ms,
    )
    return build_bar_replay_bundle(
        perp_stream=perp_s,
        mark_stream=mark_s,
        spot_stream=spot_s,
        funding_stream=fund_s,
        eval_start_ms=grant.eval_start_ms,
        eval_end_ms=grant.eval_end_ms,
        terms=terms,
        term_basis=grant.term_basis,
        bar_execution_mode=grant.bar_execution_mode,
        capacity_budget_mode=grant.capacity_budget_mode,
        intrabar_probe_order=grant.intrabar_probe_order,
        observation_lag_ms=observation_lag_ms,
    )


def run_dev_granted_study(
    grant: DevGrantContract,
    *,
    allow_dev_outcome_run: bool = False,
    terms: Terms | None = None,
) -> PairedStudySuiteReport:
    """Runnable entrypoint executing EVERY bound choice/scenario of a DevGrantContract."""
    if not allow_dev_outcome_run:
        raise ResearchError(
            "Outcome-bearing DEV execution is locked: pass allow_dev_outcome_run=True with an "
            "explicit Owner-authorized DevGrantContract"
        )
    grant.verify_implementation_and_contract()
    base_terms = terms or Terms(
        D("0.01"),
        D("0.001"),
        D("0.10"),
        D("0.05"),
        grant.activation_latency_ms_list[0],
        3_000,
    )
    bundle = load_dev_study_bundle(
        grant,
        terms=base_terms,
        allow_dev_outcome_run=True,
    )
    cost_specs = tuple(COST_SCENARIO_CATALOG[name] for name in grant.cost_scenario_names)
    variant = grant.variant
    binding = grant.binding_record()

    if grant.study_id == ETH_RECOVERY_STUDY_SPEC.study_id:
        assert isinstance(variant.config, EthRecoveryConfig)
        return run_eth_recovery_suite(
            bundle,
            initial_cash=grant.initial_cash,
            terms=base_terms,
            candidate_id=grant.candidate_id,
            candidate_config=variant.config,
            cost_specs=cost_specs,
            scenarios=grant.funding_scenarios,
            activation_latencies_ms=grant.activation_latency_ms_list,
            retain_steps=False,
            grant_binding=binding,
        )
    if grant.study_id == BTC_RETEST_STUDY_SPEC.study_id:
        assert isinstance(variant.config, BtcRetestConfig)
        return run_btc_retest_suite(
            bundle,
            initial_cash=grant.initial_cash,
            terms=base_terms,
            candidate_id=grant.candidate_id,
            candidate_config=variant.config,
            cost_specs=cost_specs,
            scenarios=grant.funding_scenarios,
            activation_latencies_ms=grant.activation_latency_ms_list,
            retain_steps=False,
            grant_binding=binding,
        )
    raise ResearchError(f"Unsupported S2 bar study_id: {grant.study_id!r}")


def run_synthetic_smoke_all() -> dict[str, Any]:
    """Execute both synthetic S2 bar studies end-to-end and return verified JSON summary."""
    eth_bundle, eth_cfg, eth_terms = build_synthetic_eth_recovery_fixture()
    eth_report = run_eth_recovery_suite(
        eth_bundle,
        terms=eth_terms,
        candidate_config=eth_cfg,
        activation_latencies_ms=ALLOWED_ACTIVATION_LATENCIES_MS,
    )
    btc_bundle, btc_cfg, btc_terms = build_synthetic_btc_retest_fixture()
    btc_report = run_btc_retest_suite(
        btc_bundle,
        terms=btc_terms,
        candidate_config=btc_cfg,
        activation_latencies_ms=ALLOWED_ACTIVATION_LATENCIES_MS,
    )
    return {
        "mode": "SYNTHETIC_ONLY",
        "studies": {
            ETH_RECOVERY_STUDY_SPEC.study_id: eth_report.as_dict(),
            BTC_RETEST_STUDY_SPEC.study_id: btc_report.as_dict(),
        },
    }


def _main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "R22 S2 deterministic bar-level studies "
            "(synthetic default; validate-grant checks contract; dev requires explicit grant)"
        )
    )
    parser.add_argument(
        "--mode",
        choices=("synthetic", "validate-grant", "dev"),
        default="synthetic",
        help="Execution mode ('synthetic', 'validate-grant', or grant-locked 'dev')",
    )
    parser.add_argument(
        "--grant-json", type=Path, default=None, help="Path to Owner DEV grant JSON"
    )
    parser.add_argument(
        "--confirm-dev-grant",
        action="store_true",
        help="Explicit acknowledgement of Owner-authorized outcome-bearing DEV grant",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.mode == "synthetic":
        print(json.dumps(run_synthetic_smoke_all(), indent=2, sort_keys=True))
        return 0

    if args.mode == "validate-grant":
        if args.grant_json is None:
            raise SystemExit("validate-grant mode requires --grant-json <path>")
        raw = json.loads(args.grant_json.read_text(encoding="utf-8"))
        grant = parse_dev_grant_json(raw)
        print(
            json.dumps(
                {"status": "GRANT_CONTRACT_VALID", "binding": grant.binding_record()},
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    if args.grant_json is None or not args.confirm_dev_grant:
        raise SystemExit(
            "DEV mode requires --grant-json <path> and --confirm-dev-grant under an explicit Owner grant"
        )
    raw = json.loads(args.grant_json.read_text(encoding="utf-8"))
    grant = parse_dev_grant_json(raw)
    rep = run_dev_granted_study(grant, allow_dev_outcome_run=True)
    print(json.dumps(rep.as_dict(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
