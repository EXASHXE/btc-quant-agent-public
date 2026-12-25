"""Causal Maker Exit Execution Bounds (R2.2 Stage 2 Deliverable C1).

Implements ``S2_HYBRID_ML_PLAN.md §3 C1`` directly on the unified 5m replay engine's ``FillPolicy``
callback, closing Wave 2 defect ``P1-MICRO-01`` (where 640/647 passive fills leaked onto pricing
bar ``k0``):
  - Pairs identical ``P`` discretionary exit intents (``X3``, ``X3_PROT``, ``TIME``) against
    immediate Taker; hard stops (``PROTECTIVE``), forced liquidations, and risk/daily-loss exits
    stay immediate Taker with strict ``PROTECTIVE_FIRST`` priority.
  - Anchors reduce-only post-only limit strictly at observed ``open[k0]`` with adverse outward tick
    rounding; first eligible full bar is strictly ``>= k0 + 1`` after activation (hard invariant:
    zero same-bar ``k0`` credit, zero touch fills, zero spread double-count, never double-close).
  - Default ``TTL = 2`` eligible full bars, no repricing; skips passive placement without slack
    before cap (with explicit sensitivity including ``TIME`` within the 74h10m purge window).
  - Models post-only (GTX) rejection -> immediate Taker fallback, compares **Fixed Passive TTL2**
    vs **Hybrid Maker** (cancel on adverse completed 5m close through anchor against holder, else
    TTL2), and enforces 3s cancel latency + causal cancel-race fills -> Taker residual at next
    eligible open.
  - Evaluates all 3 execution bounds (**Optimistic Proxy**, **Zero-Fill Floor**, **Adverse-Selection
    Bound** at identical realized fill share), ``0 bp`` and ``2 bp`` Maker fees, queue/partial fill
    ratios (``100% / 50% / 25%``), break-even fill probability ``p*``, 5m/15m markout, cancel delay,
    full attribution, and disposition (``ADVANCE_TO_STAGE4_L3`` | ``CONDITIONAL_KEEP_TAKER`` |
    ``DROP_KEEP_TAKER``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

import numpy as np

from .._common import ZERO, D, ResearchError, exact
from .exec_lab.filters import floor_qty_to_grid, quantize_stop_adverse
from .exec_lab.ledger import compute_adverse_selection_bps, compute_signed_markout_bps
from .s2_v15_exec_contracts import MS_5M
from .s2_v15_exec_kernel import L3Signal
from .s2_v15_exec_tape import Tape5m, to_dec
from .s2_v15_short72_contracts import COSTS, PURGE_72H_MS
from .s2_v21_a_port import score_v21
from .s2_v22_a2_engine import (
    RISK_TIERS,
    ExitFillPlan,
    ExitIntentContext,
    PassiveAction,
    PassiveBarContext,
    PolicyCallbacks,
    UnifiedEngineConfig,
    UnifiedReplayResult,
    run_unified_replay,
)

BASE, ADV = COSTS
_ONE = D("1")
_BPS = D("10000")

MakerStyle = Literal["FIXED_TTL2", "HYBRID_TTL2"]
MakerBound = Literal["OPTIMISTIC_PROXY", "ZERO_FILL_FLOOR", "ADVERSE_SELECTION_BOUND"]
PostOnlyRejectMode = Literal["NONE", "OPEN_TICK_CROSS"]
C1Disposition = Literal["ADVANCE_TO_STAGE4_L3", "CONDITIONAL_KEEP_TAKER", "DROP_KEEP_TAKER"]

QUEUE_FILL_RATIOS: tuple[Decimal, ...] = (D("1.0"), D("0.5"), D("0.25"))
MAKER_FEE_SCENARIOS_BPS: tuple[Decimal, ...] = (D("0.0"), D("2.0"))


_DEFAULT_MAKER_FEE_BPS = D("2.0")
_DEFAULT_TICK_SIZE = D("0.01")


def is_discretionary_exit_reason(reason: str) -> bool:
    """Return True iff ``reason`` is a discretionary exit (X3, X3_PROT, TIME) eligible for C1."""
    return reason == "TIME" or reason.startswith(("X3_INVAL_", "X3P_", "XFAST_"))


@exact
def quantize_post_only_limit_adverse(raw_open: Decimal, tick: Decimal, *, pos_side: int) -> Decimal:
    """Adverse outward tick rounding for a resting reduce-only post-only exit limit.

    For a LONG position (exiting via SELL limit, ``pos_side=+1``): round UP (ceil) so the passive
    sell never crosses the bid and requires strictly higher penetration (conservative fill bound).
    For a SHORT position (exiting via BUY limit, ``pos_side=-1``): round DOWN (floor).
    Note: ``quantize_stop_adverse(px, tick, side=-pos_side)`` implements exact ceil/floor.
    """
    return quantize_stop_adverse(raw_open, tick, side=-pos_side)


@dataclass(frozen=True)
class CausalMakerConfig:
    """Configuration for one causal C1 Maker exit execution run."""

    name: str
    style: MakerStyle = "FIXED_TTL2"
    bound: MakerBound = "OPTIMISTIC_PROXY"
    ttl_bars: int = 2
    maker_fee_bps: Decimal = _DEFAULT_MAKER_FEE_BPS
    queue_fill_ratio: Decimal = _ONE
    require_cap_slack: bool = True
    allow_time_within_purge: bool = False
    instant_cancel: bool = False
    post_only_reject_mode: PostOnlyRejectMode = "OPEN_TICK_CROSS"
    allowed_adverse_keys: frozenset[tuple[str, int]] | None = None

    def __post_init__(self) -> None:
        if self.style not in ("FIXED_TTL2", "HYBRID_TTL2"):
            raise ResearchError(f"Unsupported C1 style: {self.style!r}")
        if self.bound not in ("OPTIMISTIC_PROXY", "ZERO_FILL_FLOOR", "ADVERSE_SELECTION_BOUND"):
            raise ResearchError(f"Unsupported C1 bound: {self.bound!r}")
        if type(self.ttl_bars) is not int or self.ttl_bars < 1:
            raise ResearchError(f"ttl_bars must be positive int, got {self.ttl_bars!r}")
        if self.maker_fee_bps < ZERO:
            raise ResearchError(f"maker_fee_bps must be non-negative, got {self.maker_fee_bps!r}")
        if not (ZERO <= self.queue_fill_ratio <= _ONE):
            raise ResearchError(f"queue_fill_ratio must be in [0, 1], got {self.queue_fill_ratio!r}")

    @property
    @exact
    def maker_fee_rate(self) -> Decimal:
        return self.maker_fee_bps / _BPS


@dataclass
class C1ExitIntentTrace:
    """Per-discretionary-exit causal telemetry for exact paired attribution & markout."""

    asset: str
    origin_ms: int
    pos_side: int
    exit_reason: str
    trigger_ms: int
    trigger_bar_idx: int
    intended_qty: Decimal
    placed_passive: bool
    skip_reason: str | None = None
    k0: int | None = None
    k0_open_ms: int | None = None
    arrival_open_px: Decimal | None = None
    limit_px: Decimal | None = None
    first_eligible_k: int | None = None
    post_only_rejected: bool = False
    cancel_reason: str | None = None
    cancel_bar_k: int | None = None
    race_filled_qty: Decimal = ZERO
    maker_filled_qty: Decimal = ZERO
    maker_fill_bars: list[int] = field(default_factory=list)
    k0_maker_fills: int = 0  # HARD INVARIANT: MUST ALWAYS BE 0!
    eligible_bars_worked: int = 0
    tick_size: Decimal = _DEFAULT_TICK_SIZE


class CausalMakerFillPolicy:
    """Strictly causal zero-``k0`` Maker exit ``FillPolicy`` plugged directly into A2 engine."""

    def __init__(self, cfg: CausalMakerConfig) -> None:
        self.cfg = cfg
        self.traces: dict[tuple[str, int], C1ExitIntentTrace] = {}
        self.skipped_intents: int = 0
        self.placed_intents: int = 0
        self.post_only_rejects: int = 0
        self.race_fills_count: int = 0
        self.k0_fill_violations: int = 0

    @exact
    def on_exit_intent(self, ctx: ExitIntentContext) -> ExitFillPlan:
        ep = ctx.episode
        key = (ep.asset, ep.origin_ms)
        if not is_discretionary_exit_reason(ctx.exit_reason):
            return ExitFillPlan(mode="TAKER", skip_reason="NON_DISCRETIONARY_TAKER")

        # Causal slack check BEFORE cap (k0 opens at now_ms + 5m; need k0 + ttl_bars + cancel/fallback)
        # Fallback open after 3s cancel at close[k0 + ttl] is open[k0 + ttl + 2]
        needed_bars_after_trig = 1 + self.cfg.ttl_bars + (1 if self.cfg.instant_cancel else 2)
        projected_fallback_ms = ctx.now_ms + needed_bars_after_trig * MS_5M

        skip_reason: str | None = None
        if ctx.exit_reason == "TIME":
            if not self.cfg.allow_time_within_purge:
                skip_reason = "INSUFFICIENT_SLACK_AT_TIME_CAP"
            elif projected_fallback_ms >= ep.origin_ms + PURGE_72H_MS:
                skip_reason = "INSUFFICIENT_PURGE_SLACK"
        elif self.cfg.require_cap_slack and projected_fallback_ms > ep.cap_ms:
            skip_reason = "INSUFFICIENT_SLACK_BEFORE_CAP"

        if skip_reason is not None:
            self.skipped_intents += 1
            self.traces[key] = C1ExitIntentTrace(
                asset=ep.asset,
                origin_ms=ep.origin_ms,
                pos_side=ep.side,
                exit_reason=ctx.exit_reason,
                trigger_ms=ctx.now_ms,
                trigger_bar_idx=ctx.bar_idx,
                intended_qty=ctx.remaining_qty,
                placed_passive=False,
                skip_reason=skip_reason,
                tick_size=ctx.eff_filter.tick_size,
            )
            return ExitFillPlan(mode="TAKER", skip_reason=skip_reason)

        # Compute queue/partial passive fill cap on effective lot grid (never round up)
        if self.cfg.bound == "ZERO_FILL_FLOOR" or (
            self.cfg.bound == "ADVERSE_SELECTION_BOUND"
            and self.cfg.allowed_adverse_keys is not None
            and key not in self.cfg.allowed_adverse_keys
        ):
            cap_qty = ZERO
        elif self.cfg.queue_fill_ratio < _ONE:
            cap_qty = floor_qty_to_grid(
                ctx.remaining_qty * self.cfg.queue_fill_ratio, ctx.eff_filter.effective_grid
            )
        else:
            cap_qty = ctx.remaining_qty

        self.placed_intents += 1
        self.traces[key] = C1ExitIntentTrace(
            asset=ep.asset,
            origin_ms=ep.origin_ms,
            pos_side=ep.side,
            exit_reason=ctx.exit_reason,
            trigger_ms=ctx.now_ms,
            trigger_bar_idx=ctx.bar_idx,
            intended_qty=ctx.remaining_qty,
            placed_passive=True,
            tick_size=ctx.eff_filter.tick_size,
        )
        # Anchor limit_px strictly at k0 open (ZERO lookahead at trigger bar close!)
        return ExitFillPlan(
            mode="PASSIVE_MAKER",
            limit_px=None,
            anchor_bar_k0=None,
            first_eligible_k=None,
            ttl_bars=self.cfg.ttl_bars,
            maker_fee_rate=self.cfg.maker_fee_rate,
            maker_cap_qty=cap_qty,
            meta={"tick_size": ctx.eff_filter.tick_size},
        )

    @exact
    def on_passive_open(self, ctx: PassiveBarContext) -> PassiveAction:
        ord_obj = ctx.order
        ep = ctx.episode
        key = (ep.asset, ep.origin_ms)
        tr = self.traces[key]

        # Step 1: Observe k0 open strictly after 1s activation, anchor limit_px adversely, ZERO k0 credit.
        # Model causal post-only (GTX) rejection strictly AT placement (k0 -> immediate Taker at open[k0],
        # zero free-option drift from waiting to open[k0+1]).
        if ord_obj.anchor_bar_k0 is None:
            if not ctx.tradable or ctx.open_ms < ord_obj.active_ms:
                return PassiveAction(action="CONTINUE")
            raw_open = to_dec(ctx.tape.open[ctx.k])
            tick = ord_obj.meta.get("tick_size", tr.tick_size)
            limit_px = quantize_post_only_limit_adverse(raw_open, tick, pos_side=ep.side)
            ord_obj.limit_px = limit_px
            ord_obj.anchor_bar_k0 = ctx.k
            ord_obj.first_eligible_k = ctx.k + 1  # Strictly >= k0 + 1!
            tr.k0 = ctx.k
            tr.k0_open_ms = ctx.open_ms
            tr.arrival_open_px = raw_open
            tr.limit_px = limit_px
            tr.first_eligible_k = ctx.k + 1

            # Causal placement-time GTX rejection: if open[k0] jumped strictly favorably past
            # prior completed close[k0-1] into the passive side, a post-only order at touch crosses
            # the moving book during activation -> immediate Taker fallback at open[k0] (0 delay).
            if self.cfg.post_only_reject_mode == "OPEN_TICK_CROSS" and ctx.k > 0:
                prev_close = to_dec(ctx.tape.close[ctx.k - 1])
                if (raw_open - prev_close) * Decimal(ep.side) > ZERO:
                    tr.post_only_rejected = True
                    self.post_only_rejects += 1
                    return PassiveAction(
                        action="POST_ONLY_REJECT_TAKER",
                        reason="POST_ONLY_GTX_REJECT_AT_K0",
                    )
            return PassiveAction(action="CONTINUE")

        # Step 2: 3s cancel-race check at open[k_cancel + 1] (inside the 3s cancel-in-flight window)
        if ord_obj.is_cancel_race_pending:
            if (
                ctx.tradable
                and ord_obj.limit_px is not None
                and self.cfg.bound != "ZERO_FILL_FLOOR"
                and ctx.rem_cap > ZERO
            ):
                if (
                    self.cfg.bound == "ADVERSE_SELECTION_BOUND"
                    and self.cfg.allowed_adverse_keys is not None
                    and key not in self.cfg.allowed_adverse_keys
                ):
                    return PassiveAction(action="CONTINUE")
                open_px = to_dec(ctx.tape.open[ctx.k])
                # Resting limit crossed strictly at open[k] before 3s cancel took effect
                if (open_px - ord_obj.limit_px) * Decimal(ep.side) > ZERO:
                    cap_rem = (
                        max(ZERO, ord_obj.maker_cap_qty - ord_obj.maker_filled_qty)
                        if ord_obj.maker_cap_qty is not None
                        else ord_obj.remaining
                    )
                    fill_q = min(ord_obj.remaining, cap_rem, ctx.rem_cap)
                    if fill_q > ZERO:
                        tr.race_filled_qty += fill_q
                        tr.maker_filled_qty += fill_q
                        tr.maker_fill_bars.append(ctx.k)
                        self.race_fills_count += 1
                        return PassiveAction(
                            action="RACE_FILL_THEN_TAKER",
                            fill_qty=fill_q,
                            reason="CANCEL_RACE_OPEN_FILL",
                        )
            return PassiveAction(action="CONTINUE")

        return PassiveAction(action="CONTINUE")

    @exact
    def on_passive_probe(self, ctx: PassiveBarContext, probe_field: str) -> PassiveAction:
        ord_obj = ctx.order
        ep = ctx.episode
        key = (ep.asset, ep.origin_ms)
        tr = self.traces[key]

        # HARD ZERO-k0 INVARIANT: never credit any fill on bar k0 or before first_eligible_k!
        if (
            ord_obj.anchor_bar_k0 is None
            or ord_obj.first_eligible_k is None
            or ctx.k < ord_obj.first_eligible_k
            or ord_obj.limit_px is None
        ):
            return PassiveAction(action="CONTINUE")
        if ctx.stop_hit_this_bar or ord_obj.is_cancel_race_pending or not ctx.tradable or ctx.rem_cap <= ZERO:
            return PassiveAction(action="CONTINUE")
        if self.cfg.bound == "ZERO_FILL_FLOOR":
            return PassiveAction(action="CONTINUE")
        if (
            self.cfg.bound == "ADVERSE_SELECTION_BOUND"
            and self.cfg.allowed_adverse_keys is not None
            and key not in self.cfg.allowed_adverse_keys
        ):
            return PassiveAction(action="CONTINUE")

        cap_rem = (
            max(ZERO, ord_obj.maker_cap_qty - ord_obj.maker_filled_qty)
            if ord_obj.maker_cap_qty is not None
            else ord_obj.remaining
        )
        if cap_rem <= ZERO:
            return PassiveAction(action="CONTINUE")

        # Strict penetration ONLY (zero touch fills: high > limit for LONG sell; low < limit for SHORT buy)
        penetrated = False
        if ep.side == 1 and probe_field == "high":
            penetrated = to_dec(ctx.tape.high[ctx.k]) > ord_obj.limit_px
        elif ep.side == -1 and probe_field == "low":
            penetrated = to_dec(ctx.tape.low[ctx.k]) < ord_obj.limit_px

        if not penetrated:
            return PassiveAction(action="CONTINUE")

        if ctx.k <= ord_obj.anchor_bar_k0:
            tr.k0_maker_fills += 1
            self.k0_fill_violations += 1
            raise ResearchError(f"P1-MICRO-01 violation: passive fill on anchor bar k0={ctx.k}")

        fill_q = min(ord_obj.remaining, cap_rem, ctx.rem_cap)
        if fill_q <= ZERO:
            return PassiveAction(action="CONTINUE")

        tr.maker_filled_qty += fill_q
        tr.maker_fill_bars.append(ctx.k)
        return PassiveAction(action="FILL_MAKER", fill_qty=fill_q, reason="STRICT_PENETRATION")

    @exact
    def on_passive_close(self, ctx: PassiveBarContext) -> PassiveAction:
        ord_obj = ctx.order
        ep = ctx.episode
        key = (ep.asset, ep.origin_ms)
        tr = self.traces[key]

        if ord_obj.anchor_bar_k0 is None or ord_obj.is_cancel_race_pending or ord_obj.limit_px is None:
            return PassiveAction(action="CONTINUE")

        close_px = to_dec(ctx.tape.close[ctx.k])
        adverse_close = (close_px - ord_obj.limit_px) * Decimal(ep.side) < ZERO

        # End of anchor bar k0: zero Maker fills on k0; do NOT cancel before 1st eligible bar k0+1
        # (Hybrid evaluates adverse completed close strictly on eligible bars k >= first_eligible_k).
        if ctx.k == ord_obj.anchor_bar_k0:
            return PassiveAction(action="CONTINUE")

        # Eligible full bars k >= first_eligible_k
        if ord_obj.first_eligible_k is not None and ctx.k >= ord_obj.first_eligible_k:
            if ctx.tradable or (ctx.k - ord_obj.first_eligible_k + 1) >= ord_obj.ttl_bars + 4:
                tr.eligible_bars_worked += 1
            if tr.eligible_bars_worked >= ord_obj.ttl_bars:
                tr.cancel_reason = "TTL_EXPIRED"
                tr.cancel_bar_k = ctx.k
                return PassiveAction(
                    action="CANCEL_TO_TAKER",
                    reason="TTL_EXPIRED",
                    meta={"instant_cancel": self.cfg.instant_cancel},
                )
            if self.cfg.style == "HYBRID_TTL2" and adverse_close:
                tr.cancel_reason = "HYBRID_ADVERSE_CLOSE"
                tr.cancel_bar_k = ctx.k
                return PassiveAction(
                    action="CANCEL_TO_TAKER",
                    reason="HYBRID_ADVERSE_CLOSE",
                    meta={"instant_cancel": self.cfg.instant_cancel},
                )
        return PassiveAction(action="CONTINUE")


# ---------------------------------------------------------------------------
# Paired C1 Attribution, Markout, Break-Even Solver & Full Bound Matrix
# ---------------------------------------------------------------------------


def _extract_exit_postings_by_origin(
    result: UnifiedReplayResult,
) -> dict[tuple[str, int], list[Any]]:
    by_key: dict[tuple[str, int], list[Any]] = {}
    ep_origin: dict[str, tuple[str, int]] = {}
    for tr in result.trades:
        ep = tr.episode
        ep_id = f"{ep.asset}:{ep.decision_ms}:{ep.side}:{ep.exit_label}"
        ep_origin[ep_id] = (ep.asset, ep.decision_ms)
    for p in result.postings:
        if p.episode_id is None:
            continue
        k = ep_origin.get(p.episode_id)
        if k is not None:
            by_key.setdefault(k, []).append(p)
    return by_key


def _compute_run_attribution(
    *,
    maker_res: UnifiedReplayResult,
    taker_res: UnifiedReplayResult,
    policy: CausalMakerFillPolicy,
    tapes: Mapping[str, Tape5m],
    cost_label: str,
) -> dict[str, Any]:
    """Compute complete zero-double-count C1 attribution, 5m/15m markout, and L3 delta vs Taker."""
    spec = RISK_TIERS["P"].spec
    m_stats, _ = score_v21(maker_res.to_portfolio_result(), dict(tapes), spec)
    t_stats, _ = score_v21(taker_res.to_portfolio_result(), dict(tapes), spec)

    m_trades = {(tr.episode.asset, tr.episode.decision_ms): tr for tr in maker_res.trades if tr.episode.filled}
    t_trades = {(tr.episode.asset, tr.episode.decision_ms): tr for tr in taker_res.trades if tr.episode.filled}
    m_posts = _extract_exit_postings_by_origin(maker_res)
    t_posts = _extract_exit_postings_by_origin(taker_res)

    lost_entries = sorted(set(t_trades.keys()) - set(m_trades.keys()))
    gained_entries = sorted(set(m_trades.keys()) - set(t_trades.keys()))
    lost_entries_taker_net = float(sum(t_trades[k].episode.net_usdt for k in lost_entries))
    gained_entries_maker_net = float(sum(m_trades[k].episode.net_usdt for k in gained_entries))

    # Separate paired exit attribution on common origins where passive was placed
    arrival_shortfall_usdt = ZERO
    spread_capture_usdt = ZERO
    fee_savings_usdt = ZERO
    funding_delta_usdt = ZERO
    chase_cost_usdt = ZERO
    post_only_reject_delta_usdt = ZERO
    protective_collision_delta_usdt = ZERO
    maker_notional_tot = ZERO
    fallback_notional_tot = ZERO
    exit_notional_tot = ZERO
    capital_time_delta_ms = 0

    markout_5m_signed: list[float] = []
    markout_15m_signed: list[float] = []
    adv_sel_5m: list[float] = []
    adv_sel_15m: list[float] = []

    placed_count = 0
    pre_arrival_protective_stops = 0
    maker_any_fill_count = 0
    maker_full_fill_count = 0
    maker_partial_fill_count = 0
    zero_maker_timeout_count = 0
    post_only_reject_count = 0
    protective_collision_count = 0
    k0_fills_total = 0

    per_exit_records: list[dict[str, Any]] = []

    for key, tr in sorted(policy.traces.items()):
        k0_fills_total += tr.k0_maker_fills
        if not tr.placed_passive:
            continue
        if tr.k0 is None or tr.arrival_open_px is None:
            pre_arrival_protective_stops += 1
            continue
        placed_count += 1
        m_tr = m_trades.get(key)
        t_tr = t_trades.get(key)
        if m_tr is None or t_tr is None:
            continue

        m_ep, t_ep = m_tr.episode, t_tr.episode
        tape = tapes[key[0]]
        exit_side = -tr.pos_side
        arrival_px = tr.arrival_open_px
        path = m_tr.ticket.path
        taker_imp_rate = path.execution.impact
        taker_fee_rate = path.execution.fee_rate
        maker_fee_rate = policy.cfg.maker_fee_rate

        # Scale paired comparison to matched entry quantity (isolates pure exit mechanics from L3 compounding)
        scale = t_ep.filled_qty / m_ep.filled_qty if m_ep.filled_qty > ZERO else _ONE

        ep_posts = m_posts.get(key, [])
        exit_fills = [p for p in ep_posts if p.phase in ("MAKER_EXIT", "EXIT", "PROTECTIVE", "FORCED")]
        maker_qty = sum((abs(p.dq) for p in exit_fills if p.phase == "MAKER_EXIT"), ZERO)
        taker_fb_qty = sum((abs(p.dq) for p in exit_fills if p.phase == "EXIT"), ZERO)
        prot_qty = sum((abs(p.dq) for p in exit_fills if p.phase in ("PROTECTIVE", "FORCED")), ZERO)

        # Verify ZERO double-close invariant!
        tot_closed = maker_qty + taker_fb_qty + prot_qty
        if tot_closed != m_ep.filled_qty:
            raise ResearchError(
                f"C1 double-close or residual mismatch on {key}: closed={tot_closed} != entry={m_ep.filled_qty}"
            )

        if tr.post_only_rejected:
            post_only_reject_count += 1
        elif prot_qty > ZERO:
            protective_collision_count += 1
        elif maker_qty == m_ep.filled_qty:
            maker_full_fill_count += 1
            maker_any_fill_count += 1
        elif maker_qty > ZERO:
            maker_partial_fill_count += 1
            maker_any_fill_count += 1
        else:
            zero_maker_timeout_count += 1

        # Exact attribution components (in uncompounded matched-entry-qty USDT -> zero double count!)
        ep_arrival_sf = ZERO
        ep_spread_cap = ZERO
        ep_fee_sav = ZERO
        ep_chase = ZERO
        maker_exec_notional = ZERO
        maker_qty_sum = ZERO

        for p in exit_fills:
            q_s = abs(p.dq) * scale
            exit_notional_tot += q_s * arrival_px
            # Arrival shortfall = exit_side * (exec_px - arrival_open_px) * q_s
            # Positive = worse execution than arrival_px (cost); negative = price improvement
            sf_p = Decimal(exit_side) * (p.exec_price - arrival_px) * q_s
            ep_arrival_sf += sf_p
            if p.phase == "MAKER_EXIT":
                # Spread/impact saved vs immediate Taker at arrival_px (distinct from arrival price drift)
                ep_spread_cap += q_s * arrival_px * taker_imp_rate
                ep_fee_sav += q_s * (arrival_px * (1 + Decimal(exit_side) * taker_imp_rate) * taker_fee_rate - p.exec_price * maker_fee_rate)
                maker_notional_tot += q_s * p.exec_price
                maker_exec_notional += q_s * p.exec_price
                maker_qty_sum += q_s
            elif p.phase == "EXIT":
                # Chase cost = adverse price drift from arrival_px to fallback reference + taker impact
                ep_chase += Decimal(exit_side) * (p.reference - arrival_px) * q_s
                fallback_notional_tot += q_s * p.reference

        # Funding delta vs immediate Taker (scaled to matched entry qty)
        t_ep_posts = t_posts.get(key, [])
        t_fund = sum((p.funding for p in t_ep_posts if p.phase == "FUNDING"), ZERO)
        m_fund = sum((p.funding for p in ep_posts if p.phase == "FUNDING"), ZERO) * scale
        ep_fund_delta = m_fund - t_fund

        # Matched-qty paired exit net delta (Maker - Taker) on exit legs + post-k0 funding
        m_exit_cash = sum((p.dc for p in exit_fills), ZERO) * scale + m_fund
        t_exit_fills = [p for p in t_ep_posts if p.phase in ("EXIT", "PROTECTIVE", "FORCED")]
        t_exit_cash = sum((p.dc for p in t_exit_fills), ZERO) + t_fund
        paired_exit_delta_usdt = m_exit_cash - t_exit_cash

        arrival_shortfall_usdt += ep_arrival_sf
        spread_capture_usdt += ep_spread_cap
        fee_savings_usdt += ep_fee_sav
        funding_delta_usdt += ep_fund_delta
        chase_cost_usdt += ep_chase
        if tr.post_only_rejected:
            post_only_reject_delta_usdt += paired_exit_delta_usdt
        if prot_qty > ZERO:
            protective_collision_delta_usdt += paired_exit_delta_usdt
        capital_time_delta_ms += m_ep.holding_ms - t_ep.holding_ms

        # 5m & 15m post-fill markout (strictly on completed 5m closes, never interpolated sub-5m!)
        ref_fill_k = tr.maker_fill_bars[0] if tr.maker_fill_bars else tr.k0
        ref_fill_px = (
            (maker_exec_notional / maker_qty_sum)
            if maker_qty_sum > ZERO
            else (exit_fills[0].exec_price if exit_fills else arrival_px)
        )
        m5_bps = None
        m15_bps = None
        if ref_fill_k + 1 < tape.n_bars:
            px_5m = to_dec(tape.close[ref_fill_k + 1])
            s5 = compute_signed_markout_bps(exit_side, ref_fill_px, px_5m)
            a5 = compute_adverse_selection_bps(exit_side, ref_fill_px, px_5m)
            m5_bps = float(s5)
            if maker_qty > ZERO:
                markout_5m_signed.append(float(s5))
                adv_sel_5m.append(float(a5))
        if ref_fill_k + 3 < tape.n_bars:
            px_15m = to_dec(tape.close[ref_fill_k + 3])
            s15 = compute_signed_markout_bps(exit_side, ref_fill_px, px_15m)
            a15 = compute_adverse_selection_bps(exit_side, ref_fill_px, px_15m)
            m15_bps = float(s15)
            if maker_qty > ZERO:
                markout_15m_signed.append(float(s15))
                adv_sel_15m.append(float(a15))

        per_exit_records.append(
            {
                "asset": key[0],
                "origin_ms": key[1],
                "exit_reason": tr.exit_reason,
                "post_only_rejected": tr.post_only_rejected,
                "protective_collision": prot_qty > ZERO,
                "maker_filled": maker_qty > ZERO,
                "maker_share": float(maker_qty / m_ep.filled_qty) if m_ep.filled_qty > ZERO else 0.0,
                "paired_exit_delta_usdt": float(paired_exit_delta_usdt),
                "markout_5m_bps": m5_bps,
                "markout_15m_bps": m15_bps,
            }
        )

    if k0_fills_total != 0 or policy.k0_fill_violations != 0:
        raise ResearchError(f"P1-MICRO-01 violation detected: k0_fills={k0_fills_total}")

    realized_fill_share = maker_any_fill_count / placed_count if placed_count > 0 else 0.0
    l3_nav_delta = float(maker_res.final_nav - taker_res.final_nav)
    l3_ret_delta = float(m_stats["net_return"] - t_stats["net_return"])
    l3_rel_ret_lift = (
        float(m_stats["net_return"] / t_stats["net_return"] - 1.0)
        if t_stats["net_return"] > 0
        else None
    )

    return {
        "name": policy.cfg.name,
        "cost_profile": cost_label,
        "style": policy.cfg.style,
        "bound": policy.cfg.bound,
        "ttl_bars": policy.cfg.ttl_bars,
        "maker_fee_bps": float(policy.cfg.maker_fee_bps),
        "queue_fill_ratio": float(policy.cfg.queue_fill_ratio),
        "instant_cancel": policy.cfg.instant_cancel,
        "k0_maker_fills": k0_fills_total,
        "l3_metrics": {
            "final_nav": float(maker_res.final_nav),
            "taker_final_nav": float(taker_res.final_nav),
            "nav_delta_usdt": l3_nav_delta,
            "net_return": float(m_stats["net_return"]),
            "taker_net_return": float(t_stats["net_return"]),
            "net_return_delta": l3_ret_delta,
            "relative_return_lift": l3_rel_ret_lift,
            "max_dd": float(m_stats["max_dd"]),
            "taker_max_dd": float(t_stats["max_dd"]),
            "return_over_dd": m_stats["return_over_dd"],
            "taker_return_over_dd": t_stats["return_over_dd"],
            "trades": int(m_stats["trades"]),
            "taker_trades": int(t_stats["trades"]),
        },
        "counts": {
            "placed_passive": placed_count,
            "pre_arrival_protective_stops": pre_arrival_protective_stops,
            "skipped_slack": policy.skipped_intents,
            "maker_any_fill": maker_any_fill_count,
            "maker_full_fill": maker_full_fill_count,
            "maker_partial_fill": maker_partial_fill_count,
            "zero_maker_timeout": zero_maker_timeout_count,
            "post_only_rejects": post_only_reject_count,
            "protective_collisions": protective_collision_count,
            "cancel_race_fills": policy.race_fills_count,
            "realized_fill_share": realized_fill_share,
            "lost_entries_count": len(lost_entries),
            "gained_entries_count": len(gained_entries),
        },
        "attribution": {
            "arrival_shortfall_usdt": float(arrival_shortfall_usdt),
            "arrival_shortfall_bps": (
                float(arrival_shortfall_usdt / exit_notional_tot * _BPS)
                if exit_notional_tot > ZERO
                else 0.0
            ),
            "spread_capture_usdt": float(spread_capture_usdt),
            "spread_capture_bps": (
                float(spread_capture_usdt / maker_notional_tot * _BPS)
                if maker_notional_tot > ZERO
                else 0.0
            ),
            "fee_savings_usdt": float(fee_savings_usdt),
            "funding_delta_usdt": float(funding_delta_usdt),
            "post_only_reject_delta_usdt": float(post_only_reject_delta_usdt),
            "chase_cost_usdt": float(chase_cost_usdt),
            "chase_cost_bps": (
                float(chase_cost_usdt / fallback_notional_tot * _BPS)
                if fallback_notional_tot > ZERO
                else 0.0
            ),
            "protective_collision_delta_usdt": float(protective_collision_delta_usdt),
            "lost_entries_taker_net_usdt": lost_entries_taker_net,
            "gained_entries_maker_net_usdt": gained_entries_maker_net,
            "capital_time_delta_hours": float(capital_time_delta_ms / 3_600_000.0),
            "mean_maker_signed_markout_5m_bps": (
                float(np.mean(markout_5m_signed)) if markout_5m_signed else None
            ),
            "mean_maker_signed_markout_15m_bps": (
                float(np.mean(markout_15m_signed)) if markout_15m_signed else None
            ),
            "mean_maker_adverse_selection_5m_bps": (
                float(np.mean(adv_sel_5m)) if adv_sel_5m else None
            ),
            "mean_maker_adverse_selection_15m_bps": (
                float(np.mean(adv_sel_15m)) if adv_sel_15m else None
            ),
            "paired_common_exit_delta_usdt": float(
                sum(r["paired_exit_delta_usdt"] for r in per_exit_records)
            ),
        },
        "_per_exit": per_exit_records,
    }


def _solve_breakeven_fill_probability(
    opt_records: list[dict[str, Any]],
    zero_records: list[dict[str, Any]],
) -> dict[str, Any]:
    """Solve break-even fill probability p* under both uniform queue & worst-first adverse selection."""
    z_by_key = {(r["asset"], r["origin_ms"]): r["paired_exit_delta_usdt"] for r in zero_records}
    # Eligible passive candidates (excluding post-only rejects & protective collisions)
    candidates: list[tuple[tuple[str, int], float, float, float]] = []
    for r in opt_records:
        k = (r["asset"], r["origin_ms"])
        if r["post_only_rejected"] or r["protective_collision"] or k not in z_by_key:
            continue
        d_opt = float(r["paired_exit_delta_usdt"])
        d_zero = float(z_by_key[k])
        if r["maker_filled"]:
            candidates.append((k, d_opt, d_zero, d_opt - d_zero))

    if not candidates:
        return {
            "eligible_penetrated_n": 0,
            "uniform_breakeven_p": None,
            "adverse_ordered_breakeven_p": None,
            "mean_delta_if_filled_usdt": None,
            "mean_delta_if_missed_usdt": None,
        }

    # Unpenetrated / non-filled residual drag under zero-fill floor
    all_zero_sum = sum(z_by_key.values())
    pen_zero_sum = sum(c[2] for c in candidates)
    non_pen_zero_sum = all_zero_sum - pen_zero_sum

    mean_fill = float(np.mean([c[1] for c in candidates]))
    mean_miss = float(np.mean([c[2] for c in candidates]))
    # Include non-penetrated fallback drag: p * sum(d_opt - d_zero) + all_zero_sum = 0
    total_lift_if_all_pen_fill = sum(c[3] for c in candidates)
    uniform_p_pen = (
        float(-all_zero_sum / total_lift_if_all_pen_fill)
        if total_lift_if_all_pen_fill > 1e-12
        else None
    )
    uniform_p_local = (
        float(-mean_miss / (mean_fill - mean_miss)) if (mean_fill - mean_miss) > 1e-12 else None
    )

    # Adverse-selection ordering: fill smallest (d_opt - d_zero) first (most unfavorable paths!)
    ordered = sorted(candidates, key=lambda x: x[3])
    n_c = len(ordered)
    cum = all_zero_sum
    cum_curve: list[float] = []
    for _, _, _, gain in ordered:
        cum += gain
        cum_curve.append(cum)
    min_adverse_cum = float(min(cum_curve)) if cum_curve else 0.0
    min_adverse_p = float((int(np.argmin(cum_curve)) + 1) / n_c) if cum_curve else 0.0
    # Strict recovery break-even p* under worst-first adverse selection: smallest p above which
    # cumulative delta stays >= 0 for all fill shares >= p (i.e., after passing the adverse trough).
    adverse_recovery_p: float | None = None
    for idx in range(n_c):
        if all(val >= 0.0 for val in cum_curve[idx:]):
            adverse_recovery_p = float((idx + 1) / n_c)
            break

    # Arrival-benchmarked break-even p* against non-penetrated chase loss (excluding favorable delay bounce):
    # p * (n_c * mean_fill) + non_pen_zero_sum = 0 => p* = -non_pen_zero_sum / (n_c * mean_fill)
    arrival_be_p = (
        float(-non_pen_zero_sum / (n_c * mean_fill))
        if (n_c * mean_fill) > 1e-12 and non_pen_zero_sum < 0.0
        else None
    )

    return {
        "eligible_penetrated_n": n_c,
        "non_penetrated_fallback_drag_usdt": float(non_pen_zero_sum),
        "all_zero_fill_delay_usdt": float(all_zero_sum),
        "pure_passive_execution_value_vs_delay_usdt": float(total_lift_if_all_pen_fill),
        "mean_delta_if_filled_usdt": mean_fill,
        "mean_delta_if_missed_usdt": mean_miss,
        "uniform_breakeven_p_among_penetrated": uniform_p_pen,
        "uniform_breakeven_p_conditional": uniform_p_local,
        "arrival_chase_breakeven_p_among_penetrated": arrival_be_p,
        "adverse_ordered_min_delta_usdt": min_adverse_cum,
        "adverse_ordered_min_delta_at_p": min_adverse_p,
        "adverse_ordered_recovery_breakeven_p": adverse_recovery_p,
        "worst_ordered_keys": [c[0] for c in ordered],
    }


_C1_WORKER_STATE: dict[str, Any] = {}


def _init_c1_worker(
    tapes: Mapping[str, Tape5m],
    signals: Mapping[str, Sequence[L3Signal]],
    taker_by_cost: Mapping[str, UnifiedReplayResult],
) -> None:
    _C1_WORKER_STATE["tapes"] = tapes
    _C1_WORKER_STATE["signals"] = signals
    _C1_WORKER_STATE["taker_by_cost"] = taker_by_cost


def _run_c1_worker_job(job: tuple[CausalMakerConfig, bool]) -> dict[str, Any]:
    cfg, adverse = job
    tapes = _C1_WORKER_STATE["tapes"]
    signals = _C1_WORKER_STATE["signals"]
    taker_by_cost = _C1_WORKER_STATE["taker_by_cost"]
    cost_label = ADV if adverse else BASE
    pol = CausalMakerFillPolicy(cfg)
    res = run_unified_replay(
        tapes,
        signals,
        UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=adverse),
        callbacks=PolicyCallbacks(fill=pol),
    )
    return _compute_run_attribution(
        maker_res=res,
        taker_res=taker_by_cost[cost_label],
        policy=pol,
        tapes=tapes,
        cost_label=cost_label,
    )


def run_c1_maker_study(
    tapes: Mapping[str, Tape5m],
    signals: Mapping[str, Sequence[L3Signal]],
    *,
    taker_runs: Mapping[str, UnifiedReplayResult] | None = None,
    max_workers: int = 1,
) -> dict[str, Any]:
    """Execute complete Deliverable C1 causal Maker exit bounds study across costs, styles, bounds."""
    base_taker = (
        taker_runs[BASE]
        if taker_runs is not None and BASE in taker_runs
        else run_unified_replay(tapes, signals, UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=False))
    )
    adv_taker = (
        taker_runs[ADV]
        if taker_runs is not None and ADV in taker_runs
        else run_unified_replay(tapes, signals, UnifiedEngineConfig(tier=RISK_TIERS["P"], adverse=True))
    )
    taker_by_cost = {BASE: base_taker, ADV: adv_taker}

    def _run_batch(jobs: list[tuple[CausalMakerConfig, bool]]) -> dict[str, dict[str, Any]]:
        if max_workers <= 1 or len(jobs) <= 1:
            _init_c1_worker(tapes, signals, taker_by_cost)
            out_list = [_run_c1_worker_job(j) for j in jobs]
        else:
            with ProcessPoolExecutor(
                max_workers=min(max_workers, len(jobs)),
                initializer=_init_c1_worker,
                initargs=(tapes, signals, taker_by_cost),
            ) as ex:
                out_list = list(ex.map(_run_c1_worker_job, jobs))
        return {r["name"]: r for r in out_list}

    # Stage A: Run OPT_Q100, OPT_Q50, OPT_Q25, ZERO_FILL, cancel-0s & TIME-purge in parallel
    stage_a_jobs: list[tuple[CausalMakerConfig, bool]] = []
    combos: list[tuple[MakerStyle, Decimal, bool, str]] = []
    for style in ("FIXED_TTL2", "HYBRID_TTL2"):
        for fee_bps in MAKER_FEE_SCENARIOS_BPS:
            for adverse in (True, False):
                cost_label = ADV if adverse else BASE
                tag = f"{style}_{cost_label}_{int(fee_bps)}bp"
                combos.append((style, fee_bps, adverse, tag))
                stage_a_jobs.extend(
                    [
                        (
                            CausalMakerConfig(
                                name=f"{tag}_ZERO_FILL",
                                style=style,
                                bound="ZERO_FILL_FLOOR",
                                ttl_bars=2,
                                maker_fee_bps=fee_bps,
                                queue_fill_ratio=ZERO,
                            ),
                            adverse,
                        ),
                        (
                            CausalMakerConfig(
                                name=f"{tag}_OPT_Q100",
                                style=style,
                                bound="OPTIMISTIC_PROXY",
                                ttl_bars=2,
                                maker_fee_bps=fee_bps,
                                queue_fill_ratio=D("1.0"),
                            ),
                            adverse,
                        ),
                        (
                            CausalMakerConfig(
                                name=f"{tag}_OPT_Q50",
                                style=style,
                                bound="OPTIMISTIC_PROXY",
                                ttl_bars=2,
                                maker_fee_bps=fee_bps,
                                queue_fill_ratio=D("0.5"),
                            ),
                            adverse,
                        ),
                        (
                            CausalMakerConfig(
                                name=f"{tag}_OPT_Q25",
                                style=style,
                                bound="OPTIMISTIC_PROXY",
                                ttl_bars=2,
                                maker_fee_bps=fee_bps,
                                queue_fill_ratio=D("0.25"),
                            ),
                            adverse,
                        ),
                    ]
                )
                if adverse and fee_bps == D("2.0"):
                    stage_a_jobs.extend(
                        [
                            (
                                CausalMakerConfig(
                                    name=f"{tag}_OPT_Q100_CANCEL0S",
                                    style=style,
                                    bound="OPTIMISTIC_PROXY",
                                    ttl_bars=2,
                                    maker_fee_bps=fee_bps,
                                    queue_fill_ratio=D("1.0"),
                                    instant_cancel=True,
                                ),
                                True,
                            ),
                            (
                                CausalMakerConfig(
                                    name=f"{tag}_ZERO_FILL_CANCEL0S",
                                    style=style,
                                    bound="ZERO_FILL_FLOOR",
                                    ttl_bars=2,
                                    maker_fee_bps=fee_bps,
                                    queue_fill_ratio=ZERO,
                                    instant_cancel=True,
                                ),
                                True,
                            ),
                            (
                                CausalMakerConfig(
                                    name=f"{style}_ADV_2bp_TIME_PURGE_OPT_Q100",
                                    style=style,
                                    bound="OPTIMISTIC_PROXY",
                                    ttl_bars=2,
                                    maker_fee_bps=D("2.0"),
                                    queue_fill_ratio=D("1.0"),
                                    allow_time_within_purge=True,
                                ),
                                True,
                            ),
                            (
                                CausalMakerConfig(
                                    name=f"{style}_ADV_2bp_TIME_PURGE_ZERO_FILL",
                                    style=style,
                                    bound="ZERO_FILL_FLOOR",
                                    ttl_bars=2,
                                    maker_fee_bps=D("2.0"),
                                    queue_fill_ratio=ZERO,
                                    allow_time_within_purge=True,
                                ),
                                True,
                            ),
                        ]
                    )

    res_a = _run_batch(stage_a_jobs)

    # Stage B: Derive worst-first adverse-selection key sets per combo & run ADVSEL_P50/P25 in parallel
    solvers: dict[str, Any] = {}
    stage_b_jobs: list[tuple[CausalMakerConfig, bool]] = []
    for style, fee_bps, adverse, tag in combos:
        opt_100 = res_a[f"{tag}_OPT_Q100"]
        z_rep = res_a[f"{tag}_ZERO_FILL"]
        be = _solve_breakeven_fill_probability(opt_100["_per_exit"], z_rep["_per_exit"])
        worst_keys: list[tuple[str, int]] = be.pop("worst_ordered_keys")
        solvers[tag] = be
        n_pen = len(worst_keys)
        k_50 = max(1, round(0.50 * n_pen)) if n_pen else 0
        k_25 = max(1, round(0.25 * n_pen)) if n_pen else 0
        stage_b_jobs.extend(
            [
                (
                    CausalMakerConfig(
                        name=f"{tag}_ADVSEL_P50",
                        style=style,
                        bound="ADVERSE_SELECTION_BOUND",
                        ttl_bars=2,
                        maker_fee_bps=fee_bps,
                        queue_fill_ratio=D("1.0"),
                        allowed_adverse_keys=frozenset(worst_keys[:k_50]),
                    ),
                    adverse,
                ),
                (
                    CausalMakerConfig(
                        name=f"{tag}_ADVSEL_P25",
                        style=style,
                        bound="ADVERSE_SELECTION_BOUND",
                        ttl_bars=2,
                        maker_fee_bps=fee_bps,
                        queue_fill_ratio=D("1.0"),
                        allowed_adverse_keys=frozenset(worst_keys[:k_25]),
                    ),
                    adverse,
                ),
            ]
        )

    res_b = _run_batch(stage_b_jobs)
    all_res = {**res_a, **res_b}

    scenarios: list[dict[str, Any]] = []
    cancel_delay_report: dict[str, Any] = {}
    for style, fee_bps, adverse, tag in combos:
        for suffix in ("OPT_Q100", "OPT_Q50", "OPT_Q25", "ADVSEL_P50", "ADVSEL_P25", "ZERO_FILL"):
            rep = all_res[f"{tag}_{suffix}"]
            scenarios.append({k: v for k, v in rep.items() if k != "_per_exit"})
        if adverse and fee_bps == D("2.0"):
            opt_100 = all_res[f"{tag}_OPT_Q100"]
            opt_0s = all_res[f"{tag}_OPT_Q100_CANCEL0S"]
            z_rep = all_res[f"{tag}_ZERO_FILL"]
            z_0s = all_res[f"{tag}_ZERO_FILL_CANCEL0S"]
            cancel_delay_report[style] = {
                "opt_q100_3s_nav_delta": opt_100["l3_metrics"]["nav_delta_usdt"],
                "opt_q100_0s_nav_delta": opt_0s["l3_metrics"]["nav_delta_usdt"],
                "opt_q100_cancel_3s_cost_usdt": (
                    opt_100["l3_metrics"]["nav_delta_usdt"]
                    - opt_0s["l3_metrics"]["nav_delta_usdt"]
                ),
                "zero_fill_3s_nav_delta": z_rep["l3_metrics"]["nav_delta_usdt"],
                "zero_fill_0s_nav_delta": z_0s["l3_metrics"]["nav_delta_usdt"],
                "zero_fill_cancel_3s_cost_usdt": (
                    z_rep["l3_metrics"]["nav_delta_usdt"]
                    - z_0s["l3_metrics"]["nav_delta_usdt"]
                ),
            }

    time_purge_sens = {
        style: {
            "opt_q100": {
                k: v for k, v in all_res[f"{style}_ADV_2bp_TIME_PURGE_OPT_Q100"].items() if k != "_per_exit"
            },
            "zero_fill": {
                k: v for k, v in all_res[f"{style}_ADV_2bp_TIME_PURGE_ZERO_FILL"].items() if k != "_per_exit"
            },
        }
        for style in ("FIXED_TTL2", "HYBRID_TTL2")
    }

    # Strict §3 C1 Disposition Rule (ADV primary at 2bp Maker fee)
    # Require BOTH positive lower-bound vs Taker AND positive pure passive value vs zero-fill delay!
    by_name = {s["name"]: s for s in scenarios}
    opt_fixed = by_name["FIXED_TTL2_ADVERSE_PROXY_2bp_OPT_Q100"]["l3_metrics"]["nav_delta_usdt"]
    opt_hybrid = by_name["HYBRID_TTL2_ADVERSE_PROXY_2bp_OPT_Q100"]["l3_metrics"]["nav_delta_usdt"]
    best_opt_adv_2bp = max(opt_fixed, opt_hybrid)
    advsel_p50_fixed = by_name["FIXED_TTL2_ADVERSE_PROXY_2bp_ADVSEL_P50"]["l3_metrics"]["nav_delta_usdt"]
    advsel_p50_hybrid = by_name["HYBRID_TTL2_ADVERSE_PROXY_2bp_ADVSEL_P50"]["l3_metrics"]["nav_delta_usdt"]
    advsel_p25_fixed = by_name["FIXED_TTL2_ADVERSE_PROXY_2bp_ADVSEL_P25"]["l3_metrics"]["nav_delta_usdt"]
    advsel_p25_hybrid = by_name["HYBRID_TTL2_ADVERSE_PROXY_2bp_ADVSEL_P25"]["l3_metrics"]["nav_delta_usdt"]
    zero_fixed = by_name["FIXED_TTL2_ADVERSE_PROXY_2bp_ZERO_FILL"]["l3_metrics"]["nav_delta_usdt"]
    zero_hybrid = by_name["HYBRID_TTL2_ADVERSE_PROXY_2bp_ZERO_FILL"]["l3_metrics"]["nav_delta_usdt"]

    credible_lower_fixed = (
        opt_fixed > zero_fixed
        and advsel_p50_fixed > 0.0
        and advsel_p25_fixed > 0.0
        and by_name["FIXED_TTL2_BASE_PROXY_2bp_ADVSEL_P50"]["l3_metrics"]["nav_delta_usdt"] > 0.0
    )
    credible_lower_hybrid = (
        opt_hybrid > zero_hybrid
        and advsel_p50_hybrid > 0.0
        and advsel_p25_hybrid > 0.0
        and by_name["HYBRID_TTL2_BASE_PROXY_2bp_ADVSEL_P50"]["l3_metrics"]["nav_delta_usdt"] > 0.0
    )

    if best_opt_adv_2bp <= 0.0:
        disposition: C1Disposition = "DROP_KEEP_TAKER"
        rationale = (
            "Even optimistic feasible zero-k0 Maker fills (strict penetration >= k0+1 at 2 bp Maker fee) "
            "fail to beat immediate Taker on ADVERSE_PROXY; drop passive exits and keep Taker."
        )
        minimal_evidence: list[str] = []
    elif credible_lower_fixed or credible_lower_hybrid:
        disposition = "ADVANCE_TO_STAGE4_L3"
        rationale = (
            "Credible positive lower-bound execution holds under 2 bp Maker fee, strict zero-k0 "
            "penetration, 3s cancel latency, and worst-path adverse-selection bounds with BASE agreement."
        )
        minimal_evidence = []
    else:
        disposition = "CONDITIONAL_KEEP_TAKER"
        rationale = (
            "Optimistic strict-penetration zero-k0 fills are positive on ADVERSE_PROXY, but queue "
            "priority / worst-path adverse-selection / zero-fill lower bounds flip the sign vs Taker. "
            "Per S2_HYBRID_ML_PLAN.md §3 C1, retain Taker for Stage 4 L3 coupled replay and record "
            "conditional economics only."
        )
        minimal_evidence = [
            "Synchronized L1/L2 top-of-book BBO quotes (bid/ask price & depth, <=1s staleness) across ETH/BTC/SOL exit windows",
            "Trade-tape prints (aggressor side, trade price, size) to measure empirical queue fill probability p_fill vs break-even p*",
            "Measured post-only (GTX) rejection rate at arrival open and empirical 1s/3s cancel-race fill rate via exec_lab ShadowSimSink",
            "Sub-5m (1s/10s/60s) post-fill markout distribution to bound true adverse selection without 5m OHLC bar ambiguity",
        ]

    # Assert zero k0 fills globally across all C1 runs
    total_k0_fills = sum(int(s["k0_maker_fills"]) for s in scenarios)
    if total_k0_fills != 0:
        raise ResearchError(f"Global C1 P1-MICRO-01 violation: total_k0_fills={total_k0_fills}")

    return {
        "schema": "r22.v22.c1.maker_bounds.v1",
        "p1_micro_01_closed": True,
        "total_k0_maker_fills_across_all_scenarios": total_k0_fills,
        "disposition": disposition,
        "disposition_rationale": rationale,
        "retain_taker_for_stage4_l3": disposition != "ADVANCE_TO_STAGE4_L3",
        "minimal_quote_trade_evidence_required": minimal_evidence,
        "headline_adv_2bp_nav_deltas_usdt": {
            "FIXED_TTL2_OPT_Q100": by_name["FIXED_TTL2_ADVERSE_PROXY_2bp_OPT_Q100"]["l3_metrics"]["nav_delta_usdt"],
            "FIXED_TTL2_OPT_Q50": by_name["FIXED_TTL2_ADVERSE_PROXY_2bp_OPT_Q50"]["l3_metrics"]["nav_delta_usdt"],
            "FIXED_TTL2_OPT_Q25": by_name["FIXED_TTL2_ADVERSE_PROXY_2bp_OPT_Q25"]["l3_metrics"]["nav_delta_usdt"],
            "FIXED_TTL2_ADVSEL_P50": advsel_p50_fixed,
            "FIXED_TTL2_ADVSEL_P25": advsel_p25_fixed,
            "FIXED_TTL2_ZERO_FILL": zero_fixed,
            "HYBRID_TTL2_OPT_Q100": by_name["HYBRID_TTL2_ADVERSE_PROXY_2bp_OPT_Q100"]["l3_metrics"]["nav_delta_usdt"],
            "HYBRID_TTL2_OPT_Q50": by_name["HYBRID_TTL2_ADVERSE_PROXY_2bp_OPT_Q50"]["l3_metrics"]["nav_delta_usdt"],
            "HYBRID_TTL2_OPT_Q25": by_name["HYBRID_TTL2_ADVERSE_PROXY_2bp_OPT_Q25"]["l3_metrics"]["nav_delta_usdt"],
            "HYBRID_TTL2_ADVSEL_P50": advsel_p50_hybrid,
            "HYBRID_TTL2_ADVSEL_P25": advsel_p25_hybrid,
            "HYBRID_TTL2_ZERO_FILL": zero_hybrid,
        },
        "breakeven_fill_probability_solvers": solvers,
        "cancellation_delay_3s_vs_0s": cancel_delay_report,
        "time_exit_within_purge_sensitivity": time_purge_sens,
        "scenarios": scenarios,
    }


__all__ = [
    "MAKER_FEE_SCENARIOS_BPS",
    "QUEUE_FILL_RATIOS",
    "C1Disposition",
    "C1ExitIntentTrace",
    "CausalMakerConfig",
    "CausalMakerFillPolicy",
    "MakerBound",
    "MakerStyle",
    "is_discretionary_exit_reason",
    "quantize_post_only_limit_adverse",
    "run_c1_maker_study",
]
