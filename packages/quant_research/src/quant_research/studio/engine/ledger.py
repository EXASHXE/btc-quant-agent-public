"""Causal cash releases and scalar conservative portfolio bounds."""

from __future__ import annotations

import math
import sys
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ...step4.dev_loader import DEV_CUTOFF_MS

if TYPE_CHECKING:
    from ...step4.lanes.common.l3_simulator import SymbolMarginSchedule


class _FundingIndex:
    """Replay-local successful coverage checks and shifted settlement boundaries."""

    def __init__(self, ledger, end, shift):
        self.ledger = ledger
        self.end = end
        self.times = ledger.times
        self.shifted = self.times + shift if shift else self.times
        self.spell = None

    def validate_exposure_interval(self, start, end):
        if self.spell == start and self.first <= end <= self.last:
            return True, ()
        # With the same start and no intervening event, the event set is
        # identical and coverage, gap and trailing-cadence checks only tighten.
        # Never infer a failure or its timestamp from a longer interval.
        i = self.times.searchsorted(end, side="right")
        last = self.end
        if i < len(self.times):
            last = min(last, int(self.times[i]) - 1)
        if end < last and self.ledger.validate_exposure_interval(start, last)[0]:
            self.spell, self.first, self.last = start, end, last
            return True, ()
        return self.ledger.validate_exposure_interval(start, end)

    def has_settlement(self, start, end):
        i = self.shifted.searchsorted(start, side="right")
        return i < len(self.shifted) and self.shifted[i] <= end


def _accumulate(total, correction, value):
    # Match CPython sum() in insertion order, including 3.12+ compensation.
    updated = total + value
    if sys.version_info >= (3, 12):
        correction += (
            (total - updated) + value if abs(total) >= abs(value) else (value - updated) + total
        )
    return updated, correction


class _CashJournal:
    """Cache released prefixes in insertion order. Delayed queries can rewind."""

    def __init__(self):
        self.events = []
        self.prefix = [0.0]
        self.times = []
        self.ordered = True
        self.positive = []
        self.known = True
        self.correction = 0.0
        self.running = 0.0
        self.unpublished = (0.0, 0.0)

    def append(self, event):
        t, value = event
        if value > 0:
            self.positive.append(event)
            self.known &= t is not None
            if t is None:
                self.unpublished = _accumulate(*self.unpublished, value)
        if t is not None:
            self.ordered &= not self.times or t >= self.times[-1]
            self.times.append(t)
            self.events.append(event)
            self.running, self.correction = _accumulate(self.running, self.correction, value)
            self.prefix.append(self.running + self.correction)

    def released(self, t):
        if not self.ordered:
            return sum(v for r, v in self.events if r <= t)
        if not self.times or t >= self.times[-1]:
            return self.prefix[-1]
        return self.prefix[bisect_right(self.times, t)]

    def withheld(self, t):
        if not self.times:
            return self.unpublished[0] + self.unpublished[1]
        if self.ordered and self.known:
            if not self.positive or self.positive[-1][0] <= t:
                return 0.0
            start = bisect_right(self.positive, t, key=lambda x: x[0])
        else:
            start = 0
        return sum(v for r, v in self.positive[start:] if r is None or r > t)


def _mark_bar_valid_extrema(bar: Mapping[str, Any] | None) -> bool:
    if (
        bar is None
        or bool(bar.get("_is_duplicate", False))
        or not bool(bar.get("_clock_valid", True))
    ):
        return False
    op = float(bar.get("open", float("nan")))
    hi = float(bar.get("high", float("nan")))
    lo = float(bar.get("low", float("nan")))
    cl = float(bar.get("close", float("nan")))
    av = int(bar.get("available_ms", DEV_CUTOFF_MS))
    return (
        av < DEV_CUTOFF_MS
        and all(math.isfinite(x) and x > 0.0 for x in (op, hi, lo, cl))
        and hi >= max(op, cl) - 1e-12
        and lo <= min(op, cl) + 1e-12
        and hi >= lo - 1e-12
    )


def _evaluate_portfolio_risk_state(
    *,
    state_name: str,
    qtys: Mapping[str, float],
    avg_entries: Mapping[str, float],
    multipliers: Mapping[str, float],
    cash_usdt: float,
    eval_prices: Mapping[str, float],
    interval_lows: Mapping[str, float],
    interval_highs: Mapping[str, float],
    margin_schedules: Mapping[str, SymbolMarginSchedule],
    close_reserve_bp: float,
    asof_start_ms: int | None = None,
    asof_end_ms: int | None = None,
) -> dict[str, Any]:
    unrealized = 0.0
    gross = 0.0
    total_im = 0.0
    total_mm = 0.0
    total_reserve = 0.0
    worst_tier_idx = 0
    missing_margin_syms: list[str] = []
    unverified_margin_syms: list[str] = []
    expired_margin_syms: list[str] = []
    mismatched_margin_syms: list[str] = []

    for sym, q in qtys.items():
        if abs(q) <= 1e-12:
            continue
        m = multipliers[sym]
        px = eval_prices[sym]
        avg_p = avg_entries[sym]
        unrealized += q * m * (px - avg_p)
        notional = abs(q) * m * px
        n_lo = abs(q) * m * interval_lows[sym]
        n_hi = abs(q) * m * interval_highs[sym]
        gross += notional
        total_reserve += notional * (close_reserve_bp / 10_000.0)
        sched = margin_schedules.get(sym)
        if sched is None:
            missing_margin_syms.append(sym)
        elif sched.symbol != sym:
            mismatched_margin_syms.append(sym)
        elif (asof_start_ms is not None and not sched.is_effective_at(asof_start_ms)) or (
            asof_end_ms is not None and not sched.is_effective_at(asof_end_ms)
        ):
            expired_margin_syms.append(sym)
        else:
            if sched.provenance_status == "UNVERIFIED":
                unverified_margin_syms.append(sym)
            im, mm, t_idx = sched.worst_tier_margin(
                notional,
                interval_min_notional_usdt=min(n_lo, n_hi),
                interval_max_notional_usdt=max(n_lo, n_hi),
            )
            total_im += im
            total_mm += mm
            worst_tier_idx = max(worst_tier_idx, t_idx)

    eq = float(cash_usdt + unrealized)
    headroom = float(eq - (total_mm + total_reserve))
    lev = float(gross / max(eq, 1e-9)) if gross > 0.0 else 0.0
    return {
        "state_name": state_name,
        "equity_usdt": eq,
        "gross_notional_usdt": float(gross),
        "init_margin_usdt": float(total_im),
        "maint_margin_usdt": float(total_mm),
        "close_reserve_usdt": float(total_reserve),
        "maint_headroom_usdt": headroom,
        "leverage": lev,
        "worst_tier_idx": int(worst_tier_idx),
        "missing_margin_syms": tuple(missing_margin_syms),
        "unverified_margin_syms": tuple(unverified_margin_syms),
        "expired_margin_syms": tuple(expired_margin_syms),
        "mismatched_margin_syms": tuple(mismatched_margin_syms),
    }


def scalar_risk(
    t_slot,
    t_end,
    symbols,
    positions,
    pre_fill_qtys,
    pre_fill_avgs,
    pre_fill_mults,
    cash_usdt,
    pre_fill_debits_only_cash,
    post_fill_debits_only_cash,
    slot_fills_applied,
    mark_idx_by_sym,
    valid_m_scheds,
    close_reserve_bp,
    _record_violation,
    violations,
):
    """Exact event-slot bound including intermediate execution and linked hedge failure."""
    safety_unverified = liquidation_or_safety_breached = False
    # ---- Phase 6: 5-minute simultaneous adverse mark extrema & margin bound ----
    post_fill_qtys = {sym: positions[sym].qty for sym in symbols}
    post_fill_avgs = {sym: positions[sym].avg_entry_price for sym in symbols}
    post_fill_mults = {sym: positions[sym].multiplier for sym in symbols}

    held_syms = [
        sym
        for sym in symbols
        if abs(pre_fill_qtys[sym]) > 1e-12 or abs(post_fill_qtys[sym]) > 1e-12
    ]

    if not held_syms:
        slot_min_eq = float(cash_usdt)
        slot_close_eq = float(cash_usdt)
        slot_min_headroom = float(cash_usdt)
        slot_max_im = 0.0
        slot_worst_mm = 0.0
        slot_worst_res = 0.0
        slot_max_lev = 0.0
        worst_state_name = "flat"
        missing_extrema = False
    else:
        missing_extrema = False
        m_open_map: dict[str, float] = {}
        m_high_map: dict[str, float] = {}
        m_low_map: dict[str, float] = {}
        m_close_map: dict[str, float] = {}

        for sym in held_syms:
            m_bar = mark_idx_by_sym[sym].get(t_slot)
            if not _mark_bar_valid_extrema(m_bar):
                missing_extrema = True
                _record_violation(
                    t_slot,
                    sym,
                    "MISSING_HELD_EXTREMA",
                    f"Missing or invalid 5m mark_klines extrema for held {sym} at {t_slot}",
                )
                fallback = positions[sym].last_accounting_mark or positions[sym].avg_entry_price
                m_open_map[sym] = fallback
                m_high_map[sym] = fallback
                m_low_map[sym] = fallback
                m_close_map[sym] = fallback
            else:
                assert m_bar is not None
                m_open_map[sym] = float(m_bar["open"])
                m_high_map[sym] = float(m_bar["high"])
                m_low_map[sym] = float(m_bar["low"])
                m_close_map[sym] = float(m_bar["close"])
                positions[sym].last_accounting_mark = float(m_bar["close"])

        def _adverse_prices(
            q_map: Mapping[str, float],
            syms: Sequence[str] = held_syms,
            lo_m: Mapping[str, float] = m_low_map,
            hi_m: Mapping[str, float] = m_high_map,
        ) -> dict[str, float]:
            return {s: (lo_m[s] if q_map[s] > 0.0 else hi_m[s]) for s in syms}

        candidate_states: list[dict[str, Any]] = []
        # 1) Pre-fill opening gap (with funding debits before credits).
        if any(abs(pre_fill_qtys[s]) > 1e-12 for s in held_syms):
            candidate_states.append(
                _evaluate_portfolio_risk_state(
                    state_name="pre_fill_open_gap",
                    qtys={s: pre_fill_qtys[s] for s in held_syms},
                    avg_entries={s: pre_fill_avgs[s] for s in held_syms},
                    multipliers={s: pre_fill_mults[s] for s in held_syms},
                    cash_usdt=pre_fill_debits_only_cash,
                    eval_prices=m_open_map,
                    interval_lows=m_low_map,
                    interval_highs=m_high_map,
                    margin_schedules=valid_m_scheds,
                    close_reserve_bp=close_reserve_bp,
                    asof_start_ms=t_slot,
                    asof_end_ms=t_end - 1,
                )
            )

        # 2) Post-fill simultaneous adverse mark extrema (long lows + short highs simultaneously).
        if any(abs(post_fill_qtys[s]) > 1e-12 for s in held_syms):
            candidate_states.append(
                _evaluate_portfolio_risk_state(
                    state_name="post_fill_simultaneous_adverse",
                    qtys={s: post_fill_qtys[s] for s in held_syms},
                    avg_entries={s: post_fill_avgs[s] for s in held_syms},
                    multipliers={s: post_fill_mults[s] for s in held_syms},
                    cash_usdt=post_fill_debits_only_cash,
                    eval_prices=_adverse_prices(post_fill_qtys),
                    interval_lows=m_low_map,
                    interval_highs=m_high_map,
                    margin_schedules=valid_m_scheds,
                    close_reserve_bp=close_reserve_bp,
                    asof_start_ms=t_slot,
                    asof_end_ms=t_end - 1,
                )
            )

        # 3) Multi-leg intermediate orders & linked hedge failure states at t_slot.
        intermediate_im_breach_state: dict[str, Any] | None = None
        if len(slot_fills_applied) >= 2:
            orderings: list[tuple[str, list[dict[str, Any]]]] = [
                ("forward", list(slot_fills_applied)),
                ("reverse", list(reversed(slot_fills_applied))),
                (
                    "risk_inc_first",
                    sorted(
                        slot_fills_applied, key=lambda x: (not x["risk_increasing"], x["symbol"])
                    ),
                ),
            ]
            for ord_name, seq_fills in orderings:
                cur_q = {s: pre_fill_qtys[s] for s in held_syms}
                cur_avg = {s: pre_fill_avgs[s] for s in held_syms}
                cur_c = pre_fill_debits_only_cash
                for step_i, fl in enumerate(seq_fills[:-1]):
                    fs = fl["symbol"]
                    cur_q[fs] = fl["post_qty"]
                    cur_avg[fs] = fl["post_avg"]
                    cur_c += fl["cash_delta"]
                    for px_lbl, px_map in (
                        ("open", m_open_map),
                        ("adverse", _adverse_prices(cur_q)),
                    ):
                        st_inter = _evaluate_portfolio_risk_state(
                            state_name=f"leg_order:{ord_name}:{step_i}:{px_lbl}",
                            qtys=cur_q,
                            avg_entries=cur_avg,
                            multipliers={s: post_fill_mults[s] for s in held_syms},
                            cash_usdt=cur_c,
                            eval_prices=px_map,
                            interval_lows=m_low_map,
                            interval_highs=m_high_map,
                            margin_schedules=valid_m_scheds,
                            close_reserve_bp=close_reserve_bp,
                            asof_start_ms=t_slot,
                            asof_end_ms=t_end - 1,
                        )
                        candidate_states.append(st_inter)
                        if (
                            px_lbl == "open"
                            and fl["risk_increasing"]
                            and st_inter["equity_usdt"]
                            < st_inter["init_margin_usdt"] + st_inter["close_reserve_usdt"]
                            and intermediate_im_breach_state is None
                        ):
                            intermediate_im_breach_state = st_inter

            # Linked hedge failure: one leg in a group fills while sibling hedge leg fails.
            fills_by_gid: dict[str, list[dict[str, Any]]] = {}
            for fl in slot_fills_applied:
                fills_by_gid.setdefault(fl["group_id"], []).append(fl)
            for gid, g_fills in fills_by_gid.items():
                if len(g_fills) >= 2:
                    for solo in g_fills:
                        cur_q = {s: pre_fill_qtys[s] for s in held_syms}
                        cur_avg = {s: pre_fill_avgs[s] for s in held_syms}
                        cur_q[solo["symbol"]] = solo["post_qty"]
                        cur_avg[solo["symbol"]] = solo["post_avg"]
                        cur_c = pre_fill_debits_only_cash + solo["cash_delta"]
                        candidate_states.append(
                            _evaluate_portfolio_risk_state(
                                state_name=f"linked_hedge_failure:{gid}:{solo['symbol']}",
                                qtys=cur_q,
                                avg_entries=cur_avg,
                                multipliers={s: post_fill_mults[s] for s in held_syms},
                                cash_usdt=cur_c,
                                eval_prices=_adverse_prices(cur_q),
                                interval_lows=m_low_map,
                                interval_highs=m_high_map,
                                margin_schedules=valid_m_scheds,
                                close_reserve_bp=close_reserve_bp,
                                asof_start_ms=t_slot,
                                asof_end_ms=t_end - 1,
                            )
                        )

        # Aggregate worst-case conservative bound across all sub-states.
        worst_hr = min(candidate_states, key=lambda st: st["maint_headroom_usdt"])
        worst_eq = min(candidate_states, key=lambda st: st["equity_usdt"])
        slot_min_eq = float(worst_eq["equity_usdt"])
        slot_min_headroom = float(worst_hr["maint_headroom_usdt"])
        slot_max_im = float(max(st["init_margin_usdt"] for st in candidate_states))
        slot_worst_mm = float(worst_hr["maint_margin_usdt"])
        slot_worst_res = float(worst_hr["close_reserve_usdt"])
        slot_max_lev = float(max(st["leverage"] for st in candidate_states))
        worst_state_name = str(worst_hr["state_name"])

        for st in candidate_states:
            if (
                st["missing_margin_syms"]
                or st["unverified_margin_syms"]
                or st["expired_margin_syms"]
                or st["mismatched_margin_syms"]
            ):
                safety_unverified = True
                if st["missing_margin_syms"]:
                    _record_violation(
                        t_slot,
                        ",".join(st["missing_margin_syms"]),
                        "UNRESOLVED_MARGIN_BOUND",
                        "Missing SymbolMarginSchedule for held position",
                    )
                if st["expired_margin_syms"]:
                    _record_violation(
                        t_slot,
                        ",".join(st["expired_margin_syms"]),
                        "EXPIRED_MARGIN_SCHEDULE",
                        f"SymbolMarginSchedule not effective across [{t_slot}, {t_end})",
                    )
                if st["mismatched_margin_syms"]:
                    _record_violation(
                        t_slot,
                        ",".join(st["mismatched_margin_syms"]),
                        "MARGIN_SCHEDULE_SYMBOL_MISMATCH",
                        "SymbolMarginSchedule symbol does not match held symbol",
                    )

        if intermediate_im_breach_state is not None:
            liquidation_or_safety_breached = True
            _record_violation(
                t_slot,
                ",".join(held_syms),
                "INTERMEDIATE_STATE_INIT_MARGIN_BREACH",
                f"state={intermediate_im_breach_state['state_name']} "
                f"eq={intermediate_im_breach_state['equity_usdt']:.6f} "
                f"< im+reserve={intermediate_im_breach_state['init_margin_usdt'] + intermediate_im_breach_state['close_reserve_usdt']:.6f}",
            )

        if slot_min_headroom <= 0.0 or slot_min_eq <= 0.0:
            liquidation_or_safety_breached = True
            code = (
                "LIQUIDATION_BREACH"
                if slot_min_eq <= slot_worst_mm
                else "SAFETY_BREACH_MAINT_PLUS_RESERVE"
            )
            violations.append(
                {
                    "timestamp_ms": t_slot,
                    "symbol": ",".join(held_syms),
                    "code": code,
                    "detail": (
                        f"CONSERVATIVE_BOUND_BREACH_SAFETY_UNPROVED state={worst_state_name} "
                        f"min_eq={slot_min_eq:.6f} mm={slot_worst_mm:.6f} "
                        f"reserve={slot_worst_res:.6f} headroom={slot_min_headroom:.6f}"
                    ),
                }
            )

        # End-of-5m close MTM using mark_close (for reporting & hourly MTM continuity).
        close_unr = sum(
            post_fill_qtys[s] * post_fill_mults[s] * (m_close_map[s] - post_fill_avgs[s])
            for s in held_syms
            if abs(post_fill_qtys[s]) > 1e-12
        )
        slot_close_eq = float(cash_usdt + close_unr)

    return (
        slot_min_eq,
        slot_close_eq,
        slot_min_headroom,
        slot_max_im,
        slot_worst_mm,
        slot_worst_res,
        slot_max_lev,
        worst_state_name,
        missing_extrema,
        safety_unverified,
        liquidation_or_safety_breached,
    )
