"""V21-A-EXEC-MICRO: Conservative Post-Only Maker-Exit micro-simulator with adverse selection.

Implements the ratified V2.1 conservative fill-through model on 5m OHLC tapes:
  - Primary arm (``SCHEDULED_ONLY``): evaluates passive ``Post-Only`` limit exits strictly on
    non-emergency scheduled exits (``X3_INVAL_*``, ``TIME``), keeping ALL ``PROTECTIVE`` stops,
    ``X3P_*`` exits, and ALL entries on full ``ADVERSE_PROXY`` (10.0 bp/side) taker execution.
  - Strict conservative fill-through (zero optimistic touch-fill):
      * At scheduled exit activation bar ``k0`` (1s activation -> first tradable 5m open),
        place ``Post-Only`` limit at ``limit_px = open[k0]`` (``offset_bps = 0.0``).
      * Over ``ttl_bars in {1, 2, 3}`` (5m, 10m, 15m waiting window):
          - Maker fill (``maker_fee = 2.0 bp``, ``0`` impact) occurs ONLY if a tradable bar
            in ``[k0, k0 + ttl_bars)`` strictly penetrates ``limit_px`` (``high > limit_px``
            for long exit; ``low < limit_px`` for short exit) AND ``volume > 0`` AND
            protective stop was NOT triggered first (``PROTECTIVE_FIRST``).
          - If protective stop hits during TTL wait -> fills as ``PROTECTIVE`` stop
            (``low``/``high`` probe + 10.0 bp taker).
          - If TTL expires unfilled -> falls back to ``ADVERSE_PROXY`` (10.0 bp taker) at the
            next tradable 5m open ``open[k0 + ttl_bars]`` (explicitly capturing real timeout
            adverse selection / price drift during the wait).
  - Secondary diagnostic arms (strictly separated from the primary gate):
      * ``DIAG_SCHEDULED_PLUS_TRAIL``: adds passive limit exits on ``X3P_TRAIL``.
      * ``DIAG_PASSIVE_ENTRY_NO_CHASE`` & ``DIAG_PASSIVE_ENTRY_CHASE``: conservative passive
        limit entries (strict penetration over TTL) with pure ADVERSE taker exits.
  - Hard kill gate: ``>= +20%`` relative net return lift vs pure ADV Taker AND no calendar
    year degraded by ``> 2 pp`` due to unfilled drift -> ``ADVANCE_EXEC_MICRO`` vs
    ``KILL_EXEC_MICRO``.
  - Explicit caveat: 5m OHLC bars cannot observe sub-bar queue position or book depth and
    require ``V21-EXEC-LAB`` Shadow/live calibration before production adoption.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal
from heapq import heappop, heappush
from typing import Any, Literal

import numpy as np

from .._common import ZERO, D, ResearchError, exact
from .s2_v15_exec_contracts import (
    DEV_CUTOFF_MS,
    MS_1H,
    MS_4H,
    MS_5M,
    OOS_START_MS,
    EpisodeResult,
    V15AssetPath,
)
from .s2_v15_exec_kernel import L3Signal
from .s2_v15_exec_tape import Tape5m, to_dec
from .s2_v15_short72_contracts import (
    OOS_72H_FULL_DAY_END_EXCL_MS,
    PURGE_72H_MS,
    make_short72_paths,
)
from .s2_v20_port_engine import (
    CLOSE,
    FUND,
    HIGH,
    INITIAL,
    LOW,
    OPEN,
    PHASES,
    PortfolioResult,
    Ticket,
    Trade,
    _postings,
    prepare,
)
from .s2_v20_port_risk import FLOOR, TIERS, Exposure, allocate_batch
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

MAKER_FEE_BPS: Decimal = D("2.0")
MAKER_FEE_RATE: Decimal = MAKER_FEE_BPS / _BPS  # 0.0002

EXEC_MICRO_TTLS: tuple[int, ...] = (1, 2, 3)
EXEC_MICRO_FINALISTS: tuple[str, ...] = (
    "PORT_MOD_175+BATCH",
    "PORT_MOD_175+BATCH+SOL_SUB",
    "PORT_AGG_75+BATCH",
)

EligibleExitMode = Literal["TAKER_ONLY", "SCHEDULED_ONLY", "SCHEDULED_PLUS_TRAIL"]
PassiveEntryMode = Literal["TAKER", "PASSIVE_CHASE", "PASSIVE_NO_CHASE"]


@dataclass(frozen=True)
class MakerExecConfig:
    """Configuration for one conservative micro-execution arm."""

    name: str
    ttl_bars: int = 0
    eligible_exit_mode: EligibleExitMode = "TAKER_ONLY"
    passive_entry_mode: PassiveEntryMode = "TAKER"
    maker_fee_bps: Decimal = MAKER_FEE_BPS
    diagnostic_only: bool = False

    def __post_init__(self) -> None:
        if type(self.ttl_bars) is not int or self.ttl_bars < 0:
            raise ResearchError(f"ttl_bars must be non-negative int, got {self.ttl_bars!r}")
        if self.maker_fee_bps < ZERO:
            raise ResearchError(f"maker_fee_bps must be non-negative, got {self.maker_fee_bps!r}")

    @property
    @exact
    def maker_fee_rate(self) -> Decimal:
        return self.maker_fee_bps / _BPS


def is_eligible_maker_exit(exit_reason: str, mode: EligibleExitMode) -> bool:
    """Return True iff ``exit_reason`` is eligible for passive Post-Only limit execution."""
    if mode == "TAKER_ONLY":
        return False
    if exit_reason == "TIME" or exit_reason.startswith("X3_INVAL_"):
        return True
    return mode == "SCHEDULED_PLUS_TRAIL" and exit_reason == "X3P_TRAIL"


@dataclass(frozen=True)
class MakerEpisodeTrace:
    """Exact Decimal execution result + postings + micro-execution telemetry for one episode."""

    episode: EpisodeResult
    postings: tuple[tuple[int, Decimal, Decimal], ...]
    eligible_for_maker_exit: bool
    frozen_exit_reason: str
    limit_px: Decimal | None
    maker_filled_qty: Decimal
    timeout_taker_qty: Decimal
    protective_collision_during_ttl: bool
    maker_fill_bar_offset: int | None
    timeout_fallback_ref_px: Decimal | None
    timeout_adverse_selection_bps: float | None
    exit_outcome: str
    entry_maker_filled: bool = False
    entry_expired_unfilled: bool = False
    entry_timeout_chase: bool = False
    entry_timeout_adverse_bps: float | None = None


@exact
def _extract_pre_exit_state(
    ticket: Ticket,
    ep_fast: EpisodeResult,
    start_ms: int,
    tape: Tape5m,
) -> tuple[
    list[tuple[int, Decimal, Decimal]],
    list[tuple[int, Decimal, Decimal]],
    int,
    Decimal,
    Decimal,
    Decimal,
    Decimal,
    Decimal,
    Decimal,
    Decimal,
]:
    """Reconstruct exact Decimal pre-exit state immediately before the first exit fill bar ``k0``."""
    base_posts = _postings(ticket, ep_fast, start_ms, tape)
    side = ep_fast.side
    start_bar = tape.bar_index_for_open(start_ms)

    pre_posts: list[tuple[int, Decimal, Decimal]] = []
    pre_ckpts: list[tuple[int, Decimal, Decimal]] = []
    cash = ticket.nav
    qty = ZERO
    gross = ZERO
    fees = ZERO
    impact = ZERO
    funding = ZERO
    turnover = ZERO
    k0: int | None = None

    for (slot, dc, dq), (ms, after_cash, new_qty) in zip(
        base_posts, ep_fast.cash_qty_checkpoints, strict=True
    ):
        # First reduction posting is the start of the discretionary exit at open[k0]
        if dq != ZERO and abs(new_qty) < abs(qty):
            k0 = start_bar + slot // PHASES
            if slot % PHASES != OPEN:
                raise ResearchError(f"Expected scheduled exit at OPEN slot, got slot={slot}")
            break
        pre_posts.append((slot, dc, dq))
        pre_ckpts.append((ms, after_cash, new_qty))
        if dq == ZERO:
            funding += dc
        else:
            k_bar = start_bar + slot // PHASES
            ref = to_dec(tape.open[k_bar])
            px, u_fee = ticket.path.execution.quote(ref, side)
            abs_d = abs(dq)
            fee_tot = abs_d * u_fee
            imp_tot = dq * (px - ref)
            expected_dc = -(dq * px + fee_tot)
            if dc != expected_dc:
                raise ResearchError(
                    f"Entry posting conservation mismatch at {ms}: {dc} != {expected_dc}"
                )
            gross -= dq * ref
            fees += fee_tot
            impact += imp_tot
            turnover += abs_d * ref
        cash = after_cash
        qty = new_qty

    if k0 is None or qty == ZERO:
        raise ResearchError(
            f"Failed to locate scheduled exit bar k0 for {ep_fast.asset} {ep_fast.decision_ms}"
        )
    if abs(qty) != ep_fast.filled_qty:
        raise ResearchError("Pre-exit quantity does not match filled quantity")
    return pre_posts, pre_ckpts, k0, cash, qty, gross, fees, impact, funding, turnover


@exact
def _simulate_maker_exit_from_k0(
    ticket: Ticket,
    ep_fast: EpisodeResult,
    start_ms: int,
    tape: Tape5m,
    cfg: MakerExecConfig,
) -> MakerEpisodeTrace:
    """Execute conservative Post-Only Maker exit over ``[k0, k0 + ttl_bars)`` with timeout taker fallback."""
    pre_posts, pre_ckpts, k0, cash, qty, gross, fees, impact, funding, turnover = (
        _extract_pre_exit_state(ticket, ep_fast, start_ms, tape)
    )
    path = ticket.path
    terms = path.terms
    cap_frac = path.config.capacity_fraction
    side = ep_fast.side
    stop_px = ticket.stop
    maker_rate = cfg.maker_fee_rate
    start_bar = tape.bar_index_for_open(start_ms)

    cap_bars = ticket.signal.exit_spec.cap_hours * 12
    last_k = min(tape.n_bars - 1, ticket.signal.bar_idx + cap_bars + 48)
    limit_px = to_dec(tape.open[k0])
    ttl_end_k = k0 + cfg.ttl_bars

    posts = list(pre_posts)
    ckpts = list(pre_ckpts)
    triggered = False
    stopped = False
    forced = False
    protective_collision = False
    maker_filled_qty = ZERO
    timeout_taker_qty = ZERO
    timeout_ref_notional = ZERO
    maker_fill_offset: int | None = None
    exit_reason = ep_fast.exit_reason
    mark_gap_hit = ep_fast.mark_gap_exposed
    resolution_ms = -1
    free_decision_ms = 0

    f_lo = int(np.searchsorted(tape.ft, int(tape.time[k0]), side="right"))
    f_hi = int(np.searchsorted(tape.ft, int(tape.time[last_k]) + MS_5M, side="right"))
    f_cursor = f_lo

    def _record_fill(
        *,
        slot: int,
        ts_ms: int,
        fill_qty: Decimal,
        ref_px: Decimal,
        exec_px: Decimal,
        unit_fee: Decimal,
        free_ms: int,
    ) -> None:
        nonlocal cash, qty, gross, fees, impact, turnover, resolution_ms, free_decision_ms
        delta = -fill_qty if qty > ZERO else fill_qty
        fee_tot = fill_qty * unit_fee
        dc = -(delta * exec_px + fee_tot)
        cash += dc
        qty += delta
        gross -= delta * ref_px
        impact += delta * (exec_px - ref_px)
        fees += fee_tot
        turnover += fill_qty * ref_px
        posts.append((slot, dc, delta))
        ckpts.append((ts_ms, cash, qty))
        if qty == ZERO:
            resolution_ms = ts_ms
            free_decision_ms = free_ms

    def _check_maintenance(slot: int, ts_ms: int, mark_px: Decimal) -> bool:
        nonlocal forced, stopped, exit_reason
        if qty == ZERO:
            return False
        nav_now = cash + qty * mark_px
        if nav_now <= abs(qty) * mark_px * terms.maintenance:
            forced = True
            stopped = True
            exit_reason = "FORCED"
            f_px, f_fee = path.execution.quote(mark_px, -side, forced=True)
            _record_fill(
                slot=slot,
                ts_ms=ts_ms,
                fill_qty=abs(qty),
                ref_px=mark_px,
                exec_px=f_px,
                unit_fee=f_fee,
                free_ms=ts_ms,
            )
            return True
        return False

    for k in range(k0, last_k + 1):
        if qty == ZERO:
            break
        open_k = int(tape.time[k])
        close_k = open_k + MS_5M
        k_rel = k - start_bar
        tradable = bool(tape.volume[k] > 0.0)
        if not tape.mark_valid[k]:
            mark_gap_hit = True
        rem_cap = (
            tape.bar_capacity(k, lot=terms.lot, capacity_fraction=cap_frac) if tradable else ZERO
        )

        # 1. OPEN phase: maintenance check, plus taker fallback when TTL has expired (k >= ttl_end_k)
        m_open = tape.mark_price(k, "open", allow_perp_proxy=True)
        assert m_open is not None
        if _check_maintenance(k_rel * PHASES + OPEN, open_k, m_open):
            break

        if k >= ttl_end_k and (not triggered) and tradable and rem_cap > ZERO and qty != ZERO:
            fill_q = min(abs(qty), rem_cap)
            ref_open = to_dec(tape.open[k])
            t_px, t_fee = path.execution.quote(ref_open, -side)
            _record_fill(
                slot=k_rel * PHASES + OPEN,
                ts_ms=open_k,
                fill_qty=fill_q,
                ref_px=ref_open,
                exec_px=t_px,
                unit_fee=t_fee,
                free_ms=open_k + MS_5M,
            )
            rem_cap = max(ZERO, rem_cap - fill_q)
            timeout_taker_qty += fill_q
            timeout_ref_notional += fill_q * ref_open
            if qty == ZERO:
                break
            if _check_maintenance(k_rel * PHASES + OPEN, open_k, m_open):
                break

        # 2. Off-grid funding in (open_k, close_k) with PROTECTIVE_FIRST collision check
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
            if _check_maintenance(k_rel * PHASES + FUND, ft_ms, m_prev):
                break
            if tradable and qty != ZERO:
                p_probe = to_dec(tape.low[k]) if side == 1 else to_dec(tape.high[k])
                if triggered or (p_probe - stop_px) * qty <= ZERO:
                    triggered = True
                    stopped = True
                    if k < ttl_end_k:
                        protective_collision = True
                    exit_reason = "PROTECTIVE"
                    fill_q = min(abs(qty), rem_cap)
                    if fill_q > ZERO:
                        p_px, p_fee = path.execution.quote(p_probe, -side)
                        _record_fill(
                            slot=k_rel * PHASES + FUND,
                            ts_ms=ft_ms,
                            fill_qty=fill_q,
                            ref_px=p_probe,
                            exec_px=p_px,
                            unit_fee=p_fee,
                            free_ms=close_k,
                        )
                        rem_cap = max(ZERO, rem_cap - fill_q)
                        if qty == ZERO:
                            break
                        if _check_maintenance(k_rel * PHASES + FUND, ft_ms, m_prev):
                            break
            if qty != ZERO:
                fund_amt = -qty * m_prev * f_rate_d
                cash += fund_amt
                funding += fund_amt
                posts.append((k_rel * PHASES + FUND, fund_amt, ZERO))
                ckpts.append((ft_ms, cash, qty))
                if _check_maintenance(k_rel * PHASES + FUND, ft_ms, m_prev):
                    break

        if qty == ZERO:
            break

        # 3. Intrabar probes: STRICT PROTECTIVE_FIRST before passive Maker fill-through!
        p_low = to_dec(tape.low[k]) if tradable else None
        p_high = to_dec(tape.high[k]) if tradable else None
        m_low = tape.mark_price(k, "low", allow_perp_proxy=True)
        m_high = tape.mark_price(k, "high", allow_perp_proxy=True)
        assert m_low is not None and m_high is not None

        stop_hit_this_bar = bool(
            tradable
            and qty != ZERO
            and (
                (side == 1 and p_low is not None and (triggered or p_low <= stop_px))
                or (side == -1 and p_high is not None and (triggered or p_high >= stop_px))
            )
        )

        if stop_hit_this_bar:
            # Conservative PROTECTIVE_FIRST: hard stop supersedes any Maker penetration on this bar!
            if _check_maintenance(k_rel * PHASES + LOW, close_k, m_low):
                break
            if side == 1 and p_low is not None and qty != ZERO:
                triggered = True
                stopped = True
                if k < ttl_end_k:
                    protective_collision = True
                exit_reason = "PROTECTIVE"
                fill_q = min(abs(qty), rem_cap)
                if fill_q > ZERO:
                    p_px, p_fee = path.execution.quote(p_low, -side)
                    _record_fill(
                        slot=k_rel * PHASES + LOW,
                        ts_ms=close_k,
                        fill_qty=fill_q,
                        ref_px=p_low,
                        exec_px=p_px,
                        unit_fee=p_fee,
                        free_ms=close_k,
                    )
                    rem_cap = max(ZERO, rem_cap - fill_q)
                    if qty == ZERO:
                        break
                    if _check_maintenance(k_rel * PHASES + LOW, close_k, m_low):
                        break
            if qty != ZERO and _check_maintenance(k_rel * PHASES + HIGH, close_k, m_high):
                break
            if side == -1 and p_high is not None and qty != ZERO:
                triggered = True
                stopped = True
                if k < ttl_end_k:
                    protective_collision = True
                exit_reason = "PROTECTIVE"
                fill_q = min(abs(qty), rem_cap)
                if fill_q > ZERO:
                    p_px, p_fee = path.execution.quote(p_high, -side)
                    _record_fill(
                        slot=k_rel * PHASES + HIGH,
                        ts_ms=close_k,
                        fill_qty=fill_q,
                        ref_px=p_high,
                        exec_px=p_px,
                        unit_fee=p_fee,
                        free_ms=close_k,
                    )
                    rem_cap = max(ZERO, rem_cap - fill_q)
                    if qty == ZERO:
                        break
                    if _check_maintenance(k_rel * PHASES + HIGH, close_k, m_high):
                        break
        else:
            # No protective stop trigger on bar k: check maintenance + strict Maker penetration
            if _check_maintenance(k_rel * PHASES + LOW, close_k, m_low):
                break
            # Short exit (buy limit): strict penetration requires low < limit_px (touch == does NOT fill!)
            if (
                k < ttl_end_k
                and side == -1
                and tradable
                and p_low is not None
                and p_low < limit_px
                and rem_cap > ZERO
                and qty != ZERO
            ):
                fill_q = min(abs(qty), rem_cap)
                _record_fill(
                    slot=k_rel * PHASES + LOW,
                    ts_ms=close_k,
                    fill_qty=fill_q,
                    ref_px=limit_px,
                    exec_px=limit_px,
                    unit_fee=limit_px * maker_rate,
                    free_ms=close_k,
                )
                rem_cap = max(ZERO, rem_cap - fill_q)
                maker_filled_qty += fill_q
                if maker_fill_offset is None:
                    maker_fill_offset = k - k0
                if qty == ZERO:
                    break
                if _check_maintenance(k_rel * PHASES + LOW, close_k, m_low):
                    break

            if qty != ZERO and _check_maintenance(k_rel * PHASES + HIGH, close_k, m_high):
                break
            # Long exit (sell limit): strict penetration requires high > limit_px (touch == does NOT fill!)
            if (
                k < ttl_end_k
                and side == 1
                and tradable
                and p_high is not None
                and p_high > limit_px
                and rem_cap > ZERO
                and qty != ZERO
            ):
                fill_q = min(abs(qty), rem_cap)
                _record_fill(
                    slot=k_rel * PHASES + HIGH,
                    ts_ms=close_k,
                    fill_qty=fill_q,
                    ref_px=limit_px,
                    exec_px=limit_px,
                    unit_fee=limit_px * maker_rate,
                    free_ms=close_k,
                )
                rem_cap = max(ZERO, rem_cap - fill_q)
                maker_filled_qty += fill_q
                if maker_fill_offset is None:
                    maker_fill_offset = k - k0
                if qty == ZERO:
                    break
                if _check_maintenance(k_rel * PHASES + HIGH, close_k, m_high):
                    break

        # 4. CLOSE phase: on-grid funding on residual qty + maintenance
        m_close = tape.mark_price(k, "close", allow_perp_proxy=True)
        assert m_close is not None
        if _check_maintenance(k_rel * PHASES + CLOSE, close_k, m_close):
            break
        if on_grid_rate is not None and qty != ZERO:
            fund_amt = -qty * m_close * on_grid_rate
            cash += fund_amt
            funding += fund_amt
            posts.append((k_rel * PHASES + CLOSE, fund_amt, ZERO))
            ckpts.append((close_k, cash, qty))
            if _check_maintenance(k_rel * PHASES + CLOSE, close_k, m_close):
                break

    unresolved = qty != ZERO
    if unresolved:
        raise ResearchError(
            f"Unresolved Maker-exit episode on {ep_fast.asset} {ep_fast.decision_ms} ttl={cfg.ttl_bars}"
        )

    net = cash - ticket.nav
    expected_net = gross - fees - impact + funding
    if net != expected_net:
        raise ResearchError(
            f"Maker-exit Decimal conservation failure on {ep_fast.asset} {ep_fast.decision_ms}: "
            f"{net} != {expected_net}"
        )

    timeout_ref_px = timeout_ref_notional / timeout_taker_qty if timeout_taker_qty > ZERO else None
    timeout_adv_bps: float | None = None
    if timeout_ref_px is not None and limit_px > ZERO:
        # Positive bps = adverse drift against exit limit price during TTL wait
        timeout_adv_bps = float(Decimal(side) * (limit_px - timeout_ref_px) / limit_px * _BPS)

    if forced:
        outcome = "FORCED_COLLISION"
    elif protective_collision:
        outcome = "PROTECTIVE_COLLISION"
    elif maker_filled_qty == ep_fast.filled_qty:
        outcome = "MAKER_FULL"
    elif maker_filled_qty > ZERO and timeout_taker_qty > ZERO:
        outcome = "MAKER_PARTIAL_TIMEOUT"
    else:
        outcome = "TIMEOUT_TAKER"

    holding_ms = resolution_ms - ep_fast.first_fill_ms if ep_fast.first_fill_ms is not None else 0
    ep = replace(
        ep_fast,
        stopped=stopped,
        unresolved_tail=False,
        mark_gap_exposed=mark_gap_hit,
        exit_reason=exit_reason,
        resolution_ms=resolution_ms,
        holding_ms=holding_ms,
        gross_usdt=gross,
        fees_usdt=fees,
        impact_usdt=impact,
        funding_usdt=funding,
        net_usdt=net,
        gross_r=gross / ep_fast.budget,
        net_r=net / ep_fast.budget,
        turnover_usdt=turnover,
        free_decision_ms=free_decision_ms,
        cash_qty_checkpoints=tuple(ckpts),
    )
    return MakerEpisodeTrace(
        episode=ep,
        postings=tuple(posts),
        eligible_for_maker_exit=True,
        frozen_exit_reason=ep_fast.exit_reason,
        limit_px=limit_px,
        maker_filled_qty=maker_filled_qty,
        timeout_taker_qty=timeout_taker_qty,
        protective_collision_during_ttl=protective_collision,
        maker_fill_bar_offset=maker_fill_offset,
        timeout_fallback_ref_px=timeout_ref_px,
        timeout_adverse_selection_bps=timeout_adv_bps,
        exit_outcome=outcome,
    )


@exact
def _simulate_passive_entry_diagnostic(
    ticket: Ticket,
    qty: Decimal,
    start_ms: int,
    tape: Tape5m,
    cfg: MakerExecConfig,
) -> MakerEpisodeTrace:
    """Secondary diagnostic arm: conservative passive Post-Only entry with pure ADVERSE taker exits."""
    sig = ticket.signal
    path = ticket.path
    terms = path.terms
    cap_frac = path.config.capacity_fraction
    side = sig.side
    stop_px = ticket.stop
    maker_rate = cfg.maker_fee_rate
    start_bar = tape.bar_index_for_open(start_ms)
    origin_ms = sig.decision_ms
    sig_close = to_dec(tape.close[sig.bar_idx - 1])
    budget = ticket.nav * path.config.risk_fraction

    # First tradable 5m bar >= bar_idx + 1 (1s activation)
    k0 = sig.bar_idx + 1
    while k0 < tape.n_bars and tape.volume[k0] <= 0.0:
        k0 += 1
    if k0 >= tape.n_bars:
        raise ResearchError("No tradable bar for passive entry")

    limit_px = to_dec(tape.open[k0])
    ttl_end_k = min(tape.n_bars - 1, k0 + cfg.ttl_bars)

    fill_k: int | None = None
    maker_entry = False
    entry_ref_px: Decimal | None = None
    entry_exec_px: Decimal | None = None
    entry_unit_fee: Decimal = ZERO
    entry_slot = 0
    entry_ms = 0
    entry_filled_qty = ZERO
    timeout_chase = False
    entry_adv_bps: float | None = None

    for k in range(k0, ttl_end_k):
        if tape.volume[k] <= 0.0:
            continue
        rem_cap = tape.bar_capacity(k, lot=terms.lot, capacity_fraction=cap_frac)
        if rem_cap <= ZERO:
            continue
        p_low = to_dec(tape.low[k])
        p_high = to_dec(tape.high[k])
        # Strict penetration: long entry buys when low < limit_px; short entry sells when high > limit_px
        penetrated = (side == 1 and p_low < limit_px) or (side == -1 and p_high > limit_px)
        if penetrated:
            fill_k = k
            maker_entry = True
            entry_filled_qty = min(qty, rem_cap)
            entry_ref_px = limit_px
            entry_exec_px = limit_px
            entry_unit_fee = limit_px * maker_rate
            k_rel = k - start_bar
            entry_slot = k_rel * PHASES + (LOW if side == 1 else HIGH)
            entry_ms = int(tape.time[k]) + MS_5M
            break

    if fill_k is None:
        if cfg.passive_entry_mode == "PASSIVE_NO_CHASE":
            ep_unfilled = EpisodeResult(
                asset=path.asset,
                decision_ms=origin_ms,
                side=side,
                exit_label=sig.exit_spec.label,
                cost_name=path.cost.name,
                feasible=True,
                filled=False,
                stopped=False,
                unresolved_tail=False,
                mark_gap_exposed=False,
                unsupported_reason=None,
                exit_reason="MAKER_ENTRY_EXPIRED",
                budget=budget,
                planned_qty=qty,
                filled_qty=ZERO,
                entry_ref=limit_px,
                entry_vwap=None,
                stop=stop_px,
                first_fill_ms=None,
                resolution_ms=int(tape.time[ttl_end_k]),
                holding_ms=0,
                blocked_slots=0,
                gross_usdt=ZERO,
                fees_usdt=ZERO,
                impact_usdt=ZERO,
                funding_usdt=ZERO,
                net_usdt=ZERO,
                gross_r=ZERO,
                net_r=ZERO,
                turnover_usdt=ZERO,
                margin_ms=ZERO,
                max_adverse_usdt=ZERO,
                free_decision_ms=int(tape.time[ttl_end_k]),
                cash_qty_checkpoints=(),
            )
            return MakerEpisodeTrace(
                episode=ep_unfilled,
                postings=(),
                eligible_for_maker_exit=False,
                frozen_exit_reason="MAKER_ENTRY_EXPIRED",
                limit_px=limit_px,
                maker_filled_qty=ZERO,
                timeout_taker_qty=ZERO,
                protective_collision_during_ttl=False,
                maker_fill_bar_offset=None,
                timeout_fallback_ref_px=None,
                timeout_adverse_selection_bps=None,
                exit_outcome="UNFILLED",
                entry_maker_filled=False,
                entry_expired_unfilled=True,
                entry_timeout_chase=False,
                entry_timeout_adverse_bps=None,
            )

        # PASSIVE_CHASE: taker fallback at next tradable open >= ttl_end_k
        k_fb = ttl_end_k
        while k_fb < tape.n_bars and tape.volume[k_fb] <= 0.0:
            k_fb += 1
        if k_fb >= tape.n_bars:
            raise ResearchError("No tradable fallback bar for passive entry chase")
        fb_open = to_dec(tape.open[k_fb])
        rem_cap = tape.bar_capacity(k_fb, lot=terms.lot, capacity_fraction=cap_frac)
        if (fb_open - stop_px) * side <= ZERO or rem_cap <= ZERO:
            ep_rej = EpisodeResult(
                asset=path.asset,
                decision_ms=origin_ms,
                side=side,
                exit_label=sig.exit_spec.label,
                cost_name=path.cost.name,
                feasible=True,
                filled=False,
                stopped=False,
                unresolved_tail=False,
                mark_gap_exposed=False,
                unsupported_reason=None,
                exit_reason="CHASE_REJECTED_STOP_OR_CAP",
                budget=budget,
                planned_qty=qty,
                filled_qty=ZERO,
                entry_ref=limit_px,
                entry_vwap=None,
                stop=stop_px,
                first_fill_ms=None,
                resolution_ms=int(tape.time[k_fb]),
                holding_ms=0,
                blocked_slots=0,
                gross_usdt=ZERO,
                fees_usdt=ZERO,
                impact_usdt=ZERO,
                funding_usdt=ZERO,
                net_usdt=ZERO,
                gross_r=ZERO,
                net_r=ZERO,
                turnover_usdt=ZERO,
                margin_ms=ZERO,
                max_adverse_usdt=ZERO,
                free_decision_ms=int(tape.time[k_fb]) + MS_5M,
                cash_qty_checkpoints=(),
            )
            return MakerEpisodeTrace(
                episode=ep_rej,
                postings=(),
                eligible_for_maker_exit=False,
                frozen_exit_reason="CHASE_REJECTED_STOP_OR_CAP",
                limit_px=limit_px,
                maker_filled_qty=ZERO,
                timeout_taker_qty=ZERO,
                protective_collision_during_ttl=False,
                maker_fill_bar_offset=None,
                timeout_fallback_ref_px=fb_open,
                timeout_adverse_selection_bps=None,
                exit_outcome="UNFILLED",
                entry_maker_filled=False,
                entry_expired_unfilled=True,
                entry_timeout_chase=True,
                entry_timeout_adverse_bps=float(
                    Decimal(side) * (fb_open - limit_px) / limit_px * _BPS
                ),
            )
        fill_k = k_fb
        timeout_chase = True
        entry_filled_qty = min(qty, rem_cap)
        entry_ref_px = fb_open
        entry_exec_px, entry_unit_fee = path.execution.quote(fb_open, side)
        entry_slot = (k_fb - start_bar) * PHASES + OPEN
        entry_ms = int(tape.time[k_fb])
        # Positive bps = price moved adversely (higher for long buy, lower for short sell)
        entry_adv_bps = float(Decimal(side) * (fb_open - limit_px) / limit_px * _BPS)

    assert fill_k is not None and entry_ref_px is not None and entry_exec_px is not None

    # Book entry fill and step forward through frozen X3 / X3_PROT exit rules with ADVERSE taker exits
    cash = ticket.nav
    delta_in = Decimal(side) * entry_filled_qty
    fee_in = entry_filled_qty * entry_unit_fee
    dc_in = -(delta_in * entry_exec_px + fee_in)
    cash += dc_in
    open_qty = delta_in
    gross = -(delta_in * entry_ref_px)
    impact = delta_in * (entry_exec_px - entry_ref_px)
    fees = fee_in
    funding = ZERO
    turnover = entry_filled_qty * entry_ref_px
    posts: list[tuple[int, Decimal, Decimal]] = [(entry_slot, dc_in, delta_in)]
    ckpts: list[tuple[int, Decimal, Decimal]] = [(entry_ms, cash, open_qty)]

    cap_ms = origin_ms + sig.exit_spec.cap_hours * MS_1H
    protect_after_ms = origin_ms + sig.exit_spec.protect_after_hours * MS_1H
    x3_cp_set = frozenset(origin_ms + h * MS_1H for h in sig.exit_spec.x3_checkpoints_hours)
    last_k = min(tape.n_bars - 1, sig.bar_idx + sig.exit_spec.cap_hours * 12 + 48)
    x3_last_4h = sig_close
    prot_best_close: Decimal | None = None
    flattening = False
    flatten_active_ms = 0
    exit_reason = ""
    stopped = False
    triggered = False
    resolution_ms = -1
    free_decision_ms = 0
    mark_gap_hit = not bool(tape.mark_valid[sig.bar_idx - 1])

    f_lo_bar0 = int(np.searchsorted(tape.ft, entry_ms, side="right"))
    f_hi = int(np.searchsorted(tape.ft, int(tape.time[last_k]) + MS_5M, side="right"))
    f_cursor = f_lo_bar0

    def _close_fill(
        slot: int,
        ts_ms: int,
        fill_q: Decimal,
        ref_p: Decimal,
        exec_p: Decimal,
        u_fee: Decimal,
        free_m: int,
    ) -> None:
        nonlocal cash, open_qty, gross, impact, fees, turnover, resolution_ms, free_decision_ms
        d = -fill_q if open_qty > ZERO else fill_q
        ft = fill_q * u_fee
        dc = -(d * exec_p + ft)
        cash += dc
        open_qty += d
        gross -= d * ref_p
        impact += d * (exec_p - ref_p)
        fees += ft
        turnover += fill_q * ref_p
        posts.append((slot, dc, d))
        ckpts.append((ts_ms, cash, open_qty))
        if open_qty == ZERO:
            resolution_ms = ts_ms
            free_decision_ms = free_m

    # Conservative PROTECTIVE_FIRST on entry bar fill_k
    p_low0 = to_dec(tape.low[fill_k])
    p_high0 = to_dec(tape.high[fill_k])
    k0_rel = fill_k - start_bar
    close_k0 = int(tape.time[fill_k]) + MS_5M
    if (side == 1 and p_low0 <= stop_px) or (side == -1 and p_high0 >= stop_px):
        stopped = True
        triggered = True
        exit_reason = "PROTECTIVE"
        p_probe = p_low0 if side == 1 else p_high0
        px_s, fee_s = path.execution.quote(p_probe, -side)
        _close_fill(
            k0_rel * PHASES + (LOW if side == 1 else HIGH),
            close_k0,
            abs(open_qty),
            p_probe,
            px_s,
            fee_s,
            close_k0,
        )
    # Settle any funding on fill_k strictly after entry_ms (e.g. off-grid or on-grid after OPEN chase)
    while f_cursor < f_hi and int(tape.ft[f_cursor]) <= close_k0:
        ft_ms = int(tape.ft[f_cursor])
        fr_d = to_dec(tape.f_rate[f_cursor])
        f_cursor += 1
        if open_qty != ZERO:
            is_on_grid = ft_ms == close_k0
            m_ref = (
                tape.mark_price(fill_k, "close", allow_perp_proxy=True)
                if is_on_grid
                else tape.mark_price(fill_k - 1, "close", allow_perp_proxy=True)
            )
            assert m_ref is not None
            f_amt = -open_qty * m_ref * fr_d
            cash += f_amt
            funding += f_amt
            f_slot = k0_rel * PHASES + (CLOSE if is_on_grid else FUND)
            posts.append((f_slot, f_amt, ZERO))
            ckpts.append((ft_ms, cash, open_qty))

    for k in range(fill_k + 1, last_k + 1):
        if open_qty == ZERO:
            break
        open_k = int(tape.time[k])
        close_k = open_k + MS_5M
        k_rel = k - start_bar
        tradable = bool(tape.volume[k] > 0.0)
        if not tape.mark_valid[k]:
            mark_gap_hit = True
        rem_cap = (
            tape.bar_capacity(k, lot=terms.lot, capacity_fraction=cap_frac) if tradable else ZERO
        )

        if (
            flattening
            and open_k >= flatten_active_ms
            and tradable
            and rem_cap > ZERO
            and not triggered
        ):
            fq = min(abs(open_qty), rem_cap)
            ref_o = to_dec(tape.open[k])
            px_o, fee_o = path.execution.quote(ref_o, -side)
            _close_fill(k_rel * PHASES + OPEN, open_k, fq, ref_o, px_o, fee_o, open_k + MS_5M)
            rem_cap = max(ZERO, rem_cap - fq)
            if open_qty == ZERO:
                break

        on_grid_rate: Decimal | None = None
        while f_cursor < f_hi and int(tape.ft[f_cursor]) <= close_k:
            ft_ms = int(tape.ft[f_cursor])
            fr_d = to_dec(tape.f_rate[f_cursor])
            f_cursor += 1
            if ft_ms == close_k:
                on_grid_rate = fr_d
                break
            m_prev = tape.mark_price(k - 1, "close", allow_perp_proxy=True)
            assert m_prev is not None
            if tradable and open_qty != ZERO:
                probe = to_dec(tape.low[k]) if side == 1 else to_dec(tape.high[k])
                if triggered or (probe - stop_px) * open_qty <= ZERO:
                    triggered = True
                    stopped = True
                    exit_reason = "PROTECTIVE"
                    fq = min(abs(open_qty), rem_cap)
                    if fq > ZERO:
                        px_p, fee_p = path.execution.quote(probe, -side)
                        _close_fill(k_rel * PHASES + FUND, ft_ms, fq, probe, px_p, fee_p, close_k)
                        rem_cap = max(ZERO, rem_cap - fq)
                        if open_qty == ZERO:
                            break
            if open_qty != ZERO:
                f_amt = -open_qty * m_prev * fr_d
                cash += f_amt
                funding += f_amt
                posts.append((k_rel * PHASES + FUND, f_amt, ZERO))
                ckpts.append((ft_ms, cash, open_qty))

        if open_qty == ZERO:
            break

        if tradable:
            probe = to_dec(tape.low[k]) if side == 1 else to_dec(tape.high[k])
            if triggered or (probe - stop_px) * open_qty <= ZERO:
                triggered = True
                stopped = True
                exit_reason = "PROTECTIVE"
                fq = min(abs(open_qty), rem_cap)
                if fq > ZERO:
                    px_p, fee_p = path.execution.quote(probe, -side)
                    _close_fill(
                        k_rel * PHASES + (LOW if side == 1 else HIGH),
                        close_k,
                        fq,
                        probe,
                        px_p,
                        fee_p,
                        close_k,
                    )
                    rem_cap = max(ZERO, rem_cap - fq)
                    if open_qty == ZERO:
                        break

        m_close = tape.mark_price(k, "close", allow_perp_proxy=True)
        assert m_close is not None
        if on_grid_rate is not None and open_qty != ZERO:
            f_amt = -open_qty * m_close * on_grid_rate
            cash += f_amt
            funding += f_amt
            posts.append((k_rel * PHASES + CLOSE, f_amt, ZERO))
            ckpts.append((close_k, cash, open_qty))

        if open_qty == ZERO or flattening:
            continue

        bar_c = to_dec(tape.close[k])
        if close_k >= cap_ms:
            flattening = True
            exit_reason = "TIME"
            flatten_active_ms = close_k + terms.activation_ms
            continue

        prev_4h = x3_last_4h
        if close_k > origin_ms and (close_k - origin_ms) % MS_4H == 0:
            x3_last_4h = bar_c

        s_dec = Decimal(side)
        hit_x3 = (
            close_k in x3_cp_set
            and s_dec * (bar_c - sig_close) <= ZERO
            and s_dec * (bar_c - prev_4h) <= ZERO
        )
        if sig.exit_spec.kind == "X3":
            if hit_x3:
                flattening = True
                exit_reason = f"X3_INVAL_{(close_k - origin_ms) // MS_1H}H"
                flatten_active_ms = close_k + terms.activation_ms
        else:
            if close_k <= protect_after_ms:
                if hit_x3:
                    flattening = True
                    exit_reason = f"X3_INVAL_{(close_k - origin_ms) // MS_1H}H"
                    flatten_active_ms = close_k + terms.activation_ms
                elif close_k == protect_after_ms:
                    prot_best_close = bar_c
            else:
                if side == 1:
                    prot_best_close = (
                        bar_c if prot_best_close is None else max(prot_best_close, bar_c)
                    )
                    hit_floor = bar_c <= entry_ref_px
                    hit_trail = bar_c <= prot_best_close - sig.exit_spec.trail_atr_mult * sig.atr_4h
                else:
                    prot_best_close = (
                        bar_c if prot_best_close is None else min(prot_best_close, bar_c)
                    )
                    hit_floor = bar_c >= entry_ref_px
                    hit_trail = bar_c >= prot_best_close + sig.exit_spec.trail_atr_mult * sig.atr_4h
                if hit_floor or hit_trail or hit_x3:
                    flattening = True
                    exit_reason = (
                        "X3P_FLOOR_TRAIL"
                        if (hit_floor and hit_trail)
                        else (
                            "X3P_FLOOR"
                            if hit_floor
                            else (
                                "X3P_TRAIL"
                                if hit_trail
                                else f"X3_INVAL_{(close_k - origin_ms) // MS_1H}H"
                            )
                        )
                    )
                    flatten_active_ms = close_k + terms.activation_ms

    if open_qty != ZERO:
        raise ResearchError(
            f"Unresolved passive-entry diagnostic episode on {path.asset} {origin_ms}"
        )
    net = cash - ticket.nav
    if net != gross - fees - impact + funding:
        raise ResearchError("Passive-entry diagnostic Decimal conservation violation")

    ep = EpisodeResult(
        asset=path.asset,
        decision_ms=origin_ms,
        side=side,
        exit_label=sig.exit_spec.label,
        cost_name=path.cost.name,
        feasible=True,
        filled=True,
        stopped=stopped,
        unresolved_tail=False,
        mark_gap_exposed=mark_gap_hit,
        unsupported_reason=None,
        exit_reason=exit_reason,
        budget=budget,
        planned_qty=qty,
        filled_qty=entry_filled_qty,
        entry_ref=entry_ref_px,
        entry_vwap=entry_ref_px,
        stop=stop_px,
        first_fill_ms=entry_ms,
        resolution_ms=resolution_ms,
        holding_ms=resolution_ms - entry_ms,
        blocked_slots=0,
        gross_usdt=gross,
        fees_usdt=fees,
        impact_usdt=impact,
        funding_usdt=funding,
        net_usdt=net,
        gross_r=gross / budget,
        net_r=net / budget,
        turnover_usdt=turnover,
        margin_ms=ZERO,
        max_adverse_usdt=ZERO,
        free_decision_ms=free_decision_ms,
        cash_qty_checkpoints=tuple(ckpts),
    )
    return MakerEpisodeTrace(
        episode=ep,
        postings=tuple(posts),
        eligible_for_maker_exit=False,
        frozen_exit_reason=exit_reason,
        limit_px=limit_px,
        maker_filled_qty=entry_filled_qty if maker_entry else ZERO,
        timeout_taker_qty=entry_filled_qty if timeout_chase else ZERO,
        protective_collision_during_ttl=False,
        maker_fill_bar_offset=(fill_k - k0) if maker_entry else None,
        timeout_fallback_ref_px=entry_ref_px if timeout_chase else None,
        timeout_adverse_selection_bps=entry_adv_bps,
        exit_outcome="ENTRY_MAKER" if maker_entry else "ENTRY_TIMEOUT_CHASE",
        entry_maker_filled=maker_entry,
        entry_expired_unfilled=False,
        entry_timeout_chase=timeout_chase,
        entry_timeout_adverse_bps=entry_adv_bps,
    )


@exact
def simulate_episode_exec_micro(
    ticket: Ticket,
    qty: Decimal,
    start_ms: int,
    tape: Tape5m,
    cfg: MakerExecConfig,
) -> MakerEpisodeTrace:
    """Price one episode under the conservative V21-A-EXEC-MICRO Maker-exit / diagnostic model."""
    if cfg.passive_entry_mode != "TAKER":
        return _simulate_passive_entry_diagnostic(ticket, qty, start_ms, tape, cfg)

    ep_fast = ticket.price(tape, qty)
    if (
        not ep_fast.filled
        or cfg.ttl_bars == 0
        or not is_eligible_maker_exit(ep_fast.exit_reason, cfg.eligible_exit_mode)
    ):
        posts = _postings(ticket, ep_fast, start_ms, tape) if ep_fast.filled else ()
        return MakerEpisodeTrace(
            episode=ep_fast,
            postings=posts,
            eligible_for_maker_exit=False,
            frozen_exit_reason=ep_fast.exit_reason,
            limit_px=None,
            maker_filled_qty=ZERO,
            timeout_taker_qty=ZERO,
            protective_collision_during_ttl=False,
            maker_fill_bar_offset=None,
            timeout_fallback_ref_px=None,
            timeout_adverse_selection_bps=None,
            exit_outcome="TAKER_NON_ELIGIBLE" if ep_fast.filled else "UNFILLED",
        )

    return _simulate_maker_exit_from_k0(ticket, ep_fast, start_ms, tape, cfg)


# ---------------------------------------------------------------------------
# Portfolio Shared-Margin Replay & Hard Kill Gate
# ---------------------------------------------------------------------------


@exact
def simulate_portfolio_exec_micro(
    tapes: dict[str, Tape5m],
    signals: dict[str, list[L3Signal]],
    variant: SurvivalVariant,
    cfg: MakerExecConfig,
    *,
    start_ms: int = OOS_START_MS,
) -> tuple[PortfolioResult, dict[str, Any]]:
    """Exact 5m Decimal shared-margin replay under ADVERSE_PROXY with conservative Maker-exit TTL."""
    spec = TIERS[variant.tier]
    if not tapes or set(signals) != set(tapes) or start_ms % MS_5M:
        raise ResearchError("Missing EXEC-MICRO input or invalid start")
    ends = {t.last_close_ms for t in tapes.values()}
    if len(ends) != 1 or max(ends) >= DEV_CUTOFF_MS:
        raise ResearchError("Misaligned DEV tape endpoints")
    end_ms = ends.pop()
    bars = (end_ms - start_ms) // MS_5M

    schedule: dict[int, dict[str, L3Signal]] = defaultdict(dict)
    paths: dict[str, V15AssetPath] = {}
    for a, tape in tapes.items():
        if tape.asset != a or tape.bar_index_for_open(start_ms) < 1:
            raise ResearchError("Asset or warmup mismatch")
        # Always ADVERSE_PROXY (10.0 bp/side) for taker entries, stops, and timeout fallbacks!
        paths[a] = make_short72_paths(a)[1]
        for sig in signals[a]:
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

    trades: list[Trade] = []
    decisions: list[dict[str, Any]] = []
    traces: list[MakerEpisodeTrace] = []
    events: list[tuple[int, str, int, Decimal, Decimal]] = []
    busy: dict[str, Trade] = {}
    quantities: dict[str, Decimal] = defaultdict(lambda: ZERO)
    cash = INITIAL

    for t in sorted(schedule):
        slot = (t - start_ms) // MS_5M * PHASES
        while events and events[0][0] < slot:
            _, a, _, dc, dq = heappop(events)
            cash += dc
            quantities[a] += dq
        busy = {a: tr for a, tr in busy.items() if tr.episode.free_decision_ms > t}

        batch = schedule[t]
        nav, held = _compute_4h_marked_exposure(t, cash, quantities, busy, tapes)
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
            ticket, reason = prepare(tapes[a], sig, paths[a], nav, target, "A")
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
            raise ResearchError(f"EXEC-MICRO admission cap violation at {t}: {projected}")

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
            sig, path, tape = ticket.signal, ticket.path, tapes[a]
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
            if cap * ticket.unit < FLOOR * D(row["target_exact"]) * nav:
                row["reasons"].append("CAPACITY")
                continue

            trace = simulate_episode_exec_micro(ticket, qty, start_ms, tape, cfg)
            traces.append(trace)
            ep = trace.episode
            if (
                ep.unresolved_tail
                or ep.resolution_ms >= DEV_CUTOFF_MS
                or ep.resolution_ms - t > PURGE_72H_MS
                or ep.exit_reason == "FORCED"
            ):
                raise ResearchError(f"Unsafe EXEC-MICRO tail {a} {t} {ep.exit_reason}")

            if not ep.filled:
                row["reasons"].append(ep.exit_reason)
                continue

            tr = Trade(ticket, ep, trace.postings)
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
        raise ResearchError("EXEC-MICRO shared cash conservation failed")

    last = max((tr.episode.resolution_ms for tr in trades), default=start_ms)
    if last < OOS_72H_FULL_DAY_END_EXCL_MS:
        bars = min(bars, (OOS_72H_FULL_DAY_END_EXCL_MS - start_ms) // MS_5M)

    result = PortfolioResult(trades, decisions, cash, start_ms, bars)
    stats, _ = score_v21(result, tapes, spec)

    # Aggregate micro-execution telemetry
    elig = [tr for tr in traces if tr.eligible_for_maker_exit]
    n_elig = len(elig)
    maker_full = sum(1 for tr in elig if tr.exit_outcome == "MAKER_FULL")
    maker_part = sum(1 for tr in elig if tr.exit_outcome == "MAKER_PARTIAL_TIMEOUT")
    timeout_only = sum(1 for tr in elig if tr.exit_outcome == "TIMEOUT_TAKER")
    prot_coll = sum(1 for tr in elig if tr.protective_collision_during_ttl)
    adv_sel_vals = [
        tr.timeout_adverse_selection_bps
        for tr in elig
        if tr.timeout_adverse_selection_bps is not None
    ]
    bar_offsets = Counter(
        str(tr.maker_fill_bar_offset) for tr in elig if tr.maker_fill_bar_offset is not None
    )
    blended_cost_bp_side = (
        float((stats["fees_usdt"] + stats["impact_usdt"]) / stats["turnover_usdt"] * 10000.0)
        if stats["turnover_usdt"] > 0
        else None
    )

    micro = {
        "config": cfg.name,
        "ttl_bars": cfg.ttl_bars,
        "eligible_exit_mode": cfg.eligible_exit_mode,
        "passive_entry_mode": cfg.passive_entry_mode,
        "diagnostic_only": cfg.diagnostic_only,
        "total_filled_trades": stats["trades"],
        "eligible_maker_exits": n_elig,
        "eligible_fraction_of_trades": float(n_elig / stats["trades"]) if stats["trades"] else 0.0,
        "maker_full_fills": maker_full,
        "maker_partial_timeout_fills": maker_part,
        "timeout_fallback_count": timeout_only + maker_part,
        "protective_collision_during_ttl_count": prot_coll,
        "maker_fill_rate": float(maker_full / n_elig) if n_elig else 0.0,
        "timeout_fallback_rate": float((timeout_only + maker_part) / n_elig) if n_elig else 0.0,
        "protective_collision_rate": float(prot_coll / n_elig) if n_elig else 0.0,
        "maker_fill_bar_offsets": dict(sorted(bar_offsets.items())),
        "timeout_adverse_selection_mean_bps": (
            float(np.mean(adv_sel_vals)) if adv_sel_vals else 0.0
        ),
        "timeout_adverse_selection_median_bps": (
            float(np.median(adv_sel_vals)) if adv_sel_vals else 0.0
        ),
        "timeout_adverse_selection_p90_bps": (
            float(np.quantile(adv_sel_vals, 0.90)) if adv_sel_vals else 0.0
        ),
        "all_eligible_avg_adverse_drift_bps": (
            float(sum(adv_sel_vals) / n_elig) if n_elig else 0.0
        ),
        "blended_effective_cost_bp_side": blended_cost_bp_side,
        "outcome_counts": dict(Counter(tr.exit_outcome for tr in traces)),
        "entry_maker_fills": sum(1 for tr in traces if tr.entry_maker_filled),
        "entry_expired_unfilled": sum(1 for tr in traces if tr.entry_expired_unfilled),
        "entry_timeout_chases": sum(1 for tr in traces if tr.entry_timeout_chase),
        "entry_timeout_adverse_mean_bps": (
            float(
                np.mean(
                    [
                        tr.entry_timeout_adverse_bps
                        for tr in traces
                        if tr.entry_timeout_adverse_bps is not None
                    ]
                )
            )
            if any(tr.entry_timeout_adverse_bps is not None for tr in traces)
            else None
        ),
        "stats": stats,
    }
    return result, micro


def evaluate_exec_micro_gate(
    taker_stats: dict[str, Any],
    maker_stats: dict[str, Any],
) -> dict[str, Any]:
    """Ratified V2.1 hard kill gate for V21-A-EXEC-MICRO.

    Passes iff:
      - ``relative_net_return_lift >= +20%`` vs pure ADVERSE_PROXY Taker, AND
      - No calendar period (``2023``, ``2024``, ``2025``, ``2026_stub``) degraded by ``> 2 pp``.
    """
    t_ret = float(taker_stats["net_return"])
    m_ret = float(maker_stats["net_return"])
    rel_ret_lift = float((m_ret - t_ret) / abs(t_ret)) if abs(t_ret) > 1e-12 else None

    t_rdd = taker_stats["return_over_dd"]
    m_rdd = maker_stats["return_over_dd"]
    rdd_lift = (
        float(m_rdd / t_rdd - 1.0)
        if t_rdd is not None and t_rdd > 0 and m_rdd is not None
        else None
    )

    annual_delta_pp: dict[str, float] = {}
    for per in ("2023", "2024", "2025", "2026_stub"):
        tr = float(taker_stats["annual"][per]["net_return"])
        mr = float(maker_stats["annual"][per]["net_return"])
        annual_delta_pp[per] = float(100.0 * (mr - tr))
    worst_year_delta_pp = float(min(annual_delta_pp.values()))

    gate_ret_lift = bool(rel_ret_lift is not None and rel_ret_lift >= 0.20 - 1e-12)
    gate_no_year_deg = bool(worst_year_delta_pp >= -2.0 - 1e-12)
    passed = gate_ret_lift and gate_no_year_deg
    return {
        "taker_net_return": t_ret,
        "maker_net_return": m_ret,
        "relative_net_return_lift": rel_ret_lift,
        "taker_max_dd": float(taker_stats["max_dd"]),
        "maker_max_dd": float(maker_stats["max_dd"]),
        "max_dd_delta": float(maker_stats["max_dd"] - taker_stats["max_dd"]),
        "taker_rdd": t_rdd,
        "maker_rdd": m_rdd,
        "rdd_lift": rdd_lift,
        "annual_delta_pp": annual_delta_pp,
        "worst_year_delta_pp": worst_year_delta_pp,
        "gates": {
            "rel_net_return_lift_ge_20pct": gate_ret_lift,
            "no_year_degraded_gt_2pp": gate_no_year_deg,
        },
        "verdict": "ADVANCE_EXEC_MICRO" if passed else "KILL_EXEC_MICRO",
    }


def run_v21_a_exec_micro_study(
    tapes: dict[str, Tape5m],
    baseline_signals: dict[str, list[L3Signal]],
    *,
    finalists: tuple[str, ...] = EXEC_MICRO_FINALISTS,
    ttls: tuple[int, ...] = EXEC_MICRO_TTLS,
) -> dict[str, Any]:
    """Run complete V21-A-EXEC-MICRO primary & secondary diagnostic studies across finalists."""
    primary_cfgs = [
        MakerExecConfig("TAKER_ADV", ttl_bars=0, eligible_exit_mode="TAKER_ONLY"),
        *(
            MakerExecConfig(f"MAKER_TTL{ttl}", ttl_bars=ttl, eligible_exit_mode="SCHEDULED_ONLY")
            for ttl in ttls
        ),
    ]
    diag_cfgs = [
        MakerExecConfig(
            "DIAG_PLUS_TRAIL_TTL2",
            ttl_bars=2,
            eligible_exit_mode="SCHEDULED_PLUS_TRAIL",
            diagnostic_only=True,
        ),
        MakerExecConfig(
            "DIAG_PASSIVE_ENTRY_NO_CHASE_TTL2",
            ttl_bars=2,
            eligible_exit_mode="TAKER_ONLY",
            passive_entry_mode="PASSIVE_NO_CHASE",
            diagnostic_only=True,
        ),
        MakerExecConfig(
            "DIAG_PASSIVE_ENTRY_CHASE_TTL2",
            ttl_bars=2,
            eligible_exit_mode="TAKER_ONLY",
            passive_entry_mode="PASSIVE_CHASE",
            diagnostic_only=True,
        ),
    ]

    by_finalist: dict[str, Any] = {}
    any_primary_passed = False
    all_primary_best_passed = True

    for fname in finalists:
        variant = VARIANT_BY_NAME[fname]
        sigs = variant_signals_v21(variant, baseline_signals)
        primary_arms: dict[str, Any] = {}
        for cfg in primary_cfgs:
            _, micro = simulate_portfolio_exec_micro(tapes, sigs, variant, cfg)
            primary_arms[cfg.name] = micro

        taker_stats = primary_arms["TAKER_ADV"]["stats"]
        gates_by_ttl: dict[str, Any] = {}
        for ttl in ttls:
            arm_name = f"MAKER_TTL{ttl}"
            gates_by_ttl[arm_name] = evaluate_exec_micro_gate(
                taker_stats, primary_arms[arm_name]["stats"]
            )

        best_ttl_name = max(
            (f"MAKER_TTL{ttl}" for ttl in ttls),
            key=lambda k: primary_arms[k]["stats"]["net_return"],
        )
        best_passed = gates_by_ttl[best_ttl_name]["verdict"] == "ADVANCE_EXEC_MICRO"
        if any(g["verdict"] == "ADVANCE_EXEC_MICRO" for g in gates_by_ttl.values()):
            any_primary_passed = True
        if not best_passed:
            all_primary_best_passed = False

        diag_arms: dict[str, Any] = {}
        for dcfg in diag_cfgs:
            _, dmicro = simulate_portfolio_exec_micro(tapes, sigs, variant, dcfg)
            dmicro["comparison_vs_taker"] = evaluate_exec_micro_gate(taker_stats, dmicro["stats"])
            diag_arms[dcfg.name] = dmicro

        by_finalist[fname] = {
            "primary_arms": primary_arms,
            "gates_by_ttl": gates_by_ttl,
            "best_ttl_arm": best_ttl_name,
            "finalist_verdict": gates_by_ttl[best_ttl_name]["verdict"],
            "diagnostic_arms": diag_arms,
        }

    overall_verdict = (
        "ADVANCE_EXEC_MICRO"
        if (any_primary_passed and all_primary_best_passed)
        else "KILL_EXEC_MICRO"
    )
    return {
        "m_v21_increment": 0,
        "maker_fee_bps": float(MAKER_FEE_BPS),
        "taker_cost_bps_per_side": 10.0,
        "ttls_bars": list(ttls),
        "finalists": by_finalist,
        "overall_verdict": overall_verdict,
        "ohlc_queue_caveat": (
            "5m OHLC tapes cannot observe sub-bar L2 queue position, orderbook depth, or "
            "Post-Only reject/re-quote retries; strict fill-through penetration (high > limit "
            "or low < limit) is an upper-bound offline screen requiring V21-EXEC-LAB Shadow/live "
            "telemetry calibration before production execution sizing."
        ),
    }


__all__ = [
    "EXEC_MICRO_FINALISTS",
    "EXEC_MICRO_TTLS",
    "MAKER_FEE_BPS",
    "MAKER_FEE_RATE",
    "EligibleExitMode",
    "MakerEpisodeTrace",
    "MakerExecConfig",
    "PassiveEntryMode",
    "evaluate_exec_micro_gate",
    "is_eligible_maker_exit",
    "run_v21_a_exec_micro_study",
    "simulate_episode_exec_micro",
    "simulate_portfolio_exec_micro",
]
