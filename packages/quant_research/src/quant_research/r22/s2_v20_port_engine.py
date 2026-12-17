"""Shared-margin DEV replay over aligned 5m tapes.

The frozen managers have no cross-symbol exit inputs. Price their execution paths
once per ticket, then merge *postings*, never terminal returns. The order book
sees only postings through the completed close. Cash uses lifecycle's self-financing
convention (cash + signed quantity * mark = equity). No leg adds starting capital.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal
from heapq import heappop, heappush

from .._common import ZERO, D, ResearchError, exact
from .s2_v15_exec_contracts import (
    DEV_CUTOFF_MS,
    MS_4H,
    MS_5M,
    MS_DAY,
    OOS_START_MS,
    EpisodeResult,
    V15AssetPath,
)
from .s2_v15_exec_kernel import L3Signal, size_v15_entry
from .s2_v15_exec_tape import Tape5m, to_dec
from .s2_v15_short72_contracts import (
    OOS_72H_FULL_DAY_END_EXCL_MS,
    PURGE_72H_MS,
    SHORT72_CONFIG,
    make_short72_paths,
)
from .s2_v15_short72_exec import price_episode_short72_fast, run_episode_short72_lifecycle
from .s2_v20_port_risk import FLOOR, Exposure, PortfolioRiskSpec, Request, allocate_batch

INITIAL = SHORT72_CONFIG.initial_cash
# Globally ordered observation slots within a bar. Close precedes the next open.
OPEN, FUND, LOW, HIGH, CLOSE = range(5)
PHASES = 5


@dataclass(frozen=True)
class Ticket:
    signal: L3Signal
    path: V15AssetPath
    nav: Decimal
    stop: Decimal
    unit: Decimal
    mark: Decimal
    request: Request

    def price(self, tape, qty, *, direct=False):
        sig = self.signal
        runner = run_episode_short72_lifecycle if direct else price_episode_short72_fast
        return runner(
            tape,
            bar_idx=sig.bar_idx,
            side=sig.side,
            atr_4h=sig.atr_4h,
            exit_spec=sig.exit_spec,
            path=self.path,
            cash=self.nav,
            ch12_high=sig.ch12_high,
            ch12_low=sig.ch12_low,
            ticket_override=(self.stop, qty),
            strict_mark_gap_unsupported=False,
        )


@dataclass(frozen=True)
class Trade:
    ticket: Ticket
    episode: EpisodeResult
    # (5m observation slot since start, change in cash, change in quantity)
    postings: tuple[tuple[int, Decimal, Decimal], ...]

    @property
    def committed(self):
        return self.ticket.unit * self.episode.filled_qty


@dataclass
class PortfolioResult:
    trades: list[Trade]
    decisions: list[dict]
    final_nav: Decimal
    start_ms: int
    bars: int

    def actions(self):
        return {(d["ms"], d["asset"]): d["status"] != "BLOCKED" for d in self.decisions}


def slow_days(tapes: dict[str, Tape5m], days) -> frozenset[int]:
    """UTC day starts with negative BTC and negative breadth, from completed closes only."""
    if set(tapes) != {"BTCUSDT", "ETHUSDT", "SOLUSDT"}:
        raise ResearchError("P1 requires all three assets")
    slow = set()
    for day in days:
        if day % MS_DAY:
            raise ResearchError("P1 day must start at UTC midnight")
        down = []
        for a, tape in tapes.items():
            k = tape.bar_index_for_open(day)
            j = tape.bar_index_for_open(day - 7 * MS_DAY)
            if not j:
                raise ResearchError("Missing P1 warmup close")
            if tape.close[k - 1] < tape.close[j - 1]:
                down.append(a)
        if "BTCUSDT" in down and len(down) >= 2:
            slow.add(day)
    return frozenset(slow)


def prepare(tape, sig, path, nav, target, sleeve="A"):
    k = sig.bar_idx - 1
    close = to_dec(tape.close[k])
    mark = tape.mark_price(k, "close", allow_perp_proxy=False)
    stop, _, _, reason = size_v15_entry(
        asset=path.asset,
        decision_ms=sig.decision_ms,
        perp_close=close,
        mark_close=mark,
        atr_4h=sig.atr_4h,
        side=sig.side,
        nav=nav,
        path=path,
    )
    if reason or stop is None or mark is None:
        return None, reason
    unit = abs(path.execution.quote(close, sig.side)[0] - stop)
    f = path.filters.resolve(sig.decision_ms)
    request = Request(
        sig.side,
        target,
        mark / unit,
        sleeve,
        f.lot_step * unit / nav,
        max(f.min_qty, f.min_notional / close) * unit / nav,
    )
    return Ticket(sig, path, nav, stop, unit, mark, request), None


def _postings(ticket, ep, start_ms, tape):
    cash, qty = ticket.nav, ZERO
    out = []
    for ms, after, new in ep.cash_qty_checkpoints:
        k, offset = divmod(ms - start_ms, MS_5M)
        if offset:
            # Off-grid funding (and protective collision) precedes both probes.
            slot = k * PHASES + FUND
        elif new == qty:
            slot = k * PHASES - 1  # on-grid funding at close
        elif abs(new) > abs(qty) or not ep.stopped or (not new and ep.free_decision_ms > ms):
            slot = k * PHASES  # all entry and discretionary fills match at open
        else:
            # A protective close frees the decision at its probe timestamp, an
            # open fill only one bar later. For a partial, identify the actual
            # reference from the exact ledger debit (remaining stop can gap).
            slot = (k - 1) * PHASES + (LOW if ep.side == 1 else HIGH)
            if new:
                bar = tape.bar_index_for_open(ms)
                probe = tape.low if ep.side == 1 else tape.high
                price, fee = ticket.path.execution.quote(to_dec(probe[bar - 1]), -ep.side)
                if cash - (new - qty) * price - abs(new - qty) * fee != after:
                    slot = k * PHASES
        if new != qty and not offset:
            field = ("open", None, "low", "high", None)[slot % PHASES]
            index = tape.bar_index_for_open(start_ms) + slot // PHASES
            ref = to_dec(getattr(tape, field)[index])
            price, fee = ticket.path.execution.quote(ref, 1 if new > qty else -1)
            if cash - (new - qty) * price - abs(new - qty) * fee != after:
                raise ResearchError("Execution phase does not reconcile with quoted fill")
        if out and slot < out[-1][0]:
            raise ResearchError("Nonchronological execution checkpoint")
        out.append((slot, after - cash, new - qty))
        cash, qty = after, new
    if qty or cash - ticket.nav != ep.net_usdt:
        raise ResearchError("Unreconciled lifecycle checkpoints")
    return tuple(out)


@exact
def simulate(
    tapes: dict[str, Tape5m],
    signals: dict[str, list[L3Signal]],
    spec: PortfolioRiskSpec,
    *,
    adverse=False,
    slow=frozenset(),
    pinned: PortfolioResult | None = None,
    base_sizing=False,
    sleeves=None,
    start_ms=OOS_START_MS,
) -> PortfolioResult:
    """Chronological portfolio replay. Pin participation, resize on the cost path's own NAV."""
    if not tapes or set(signals) != set(tapes) or start_ms % MS_5M:
        raise ResearchError("Missing portfolio input or invalid start")
    ends = {t.last_close_ms for t in tapes.values()}
    if len(ends) != 1 or max(ends) >= DEV_CUTOFF_MS:
        raise ResearchError("Misaligned DEV tape endpoints")
    bars = (ends.pop() - start_ms) // MS_5M
    schedule = defaultdict(dict)
    plans = {(d["ms"], d["asset"]): d for d in pinned.decisions} if pinned else {}
    paths = {}
    sizing = {}
    for a, tape in tapes.items():
        if tape.asset != a or tape.bar_index_for_open(start_ms) < 1:
            raise ResearchError("Asset or warmup mismatch")
        pair = make_short72_paths(a)
        paths[a] = pair[int(adverse)]
        sizing[a] = pair[0] if base_sizing else paths[a]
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

    trades, decisions, events = [], [], []
    busy, quantities = {}, defaultdict(lambda: ZERO)
    cash = INITIAL
    for t, batch in sorted(schedule.items()):
        slot = (t - start_ms) // MS_5M * PHASES
        while events and events[0][0] < slot:
            _, a, _, dc, dq = heappop(events)
            cash += dc
            quantities[a] += dq
        busy = {a: tr for a, tr in busy.items() if tr.episode.free_decision_ms > t}
        nav, gross_a, gross, signed, notional = cash, ZERO, ZERO, ZERO, ZERO
        for a, qty in sorted(quantities.items()):
            if qty:
                ticket = busy[a].ticket
                tape = tapes[a]
                mark = tape.mark_price(
                    tape.bar_index_for_open(t) - 1, "close", allow_perp_proxy=True
                )
                nav += qty * mark
                notional += abs(qty) * mark
                gross += abs(qty) * ticket.unit
                signed += qty * ticket.unit
                if ticket.request.sleeve == "A":
                    gross_a += abs(qty) * ticket.unit
        if nav <= ZERO:
            raise ResearchError("Nonpositive portfolio NAV")
        held = Exposure(gross_a / nav, gross / nav, signed / nav, notional / nav)
        tickets, rows = {}, {}
        for a, sig in sorted(batch.items()):
            half = sig.side > 0 and (t - t % MS_DAY) in slow
            target = spec.per_trade_risk / (2 if half else 1)
            row = {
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
                "half": half,
                "batch": len(batch),
                "status": "BLOCKED",
                "reasons": [],
            }
            rows[a] = row
            decisions.append(row)
            if a in busy:
                row["reasons"] = ["SAME_SYMBOL"]
                continue
            ticket, reason = prepare(
                tapes[a], sig, sizing[a], nav, target, (sleeves or {}).get(a, "A")
            )
            if ticket is None:
                row.update(reasons=["CAPACITY"], detail=reason)
                continue
            if pinned:
                reference = plans[t, a]
                if reference["status"] == "BLOCKED":
                    row["reasons"] = reference["reasons"].copy()
                    continue
                # Pin the pre-lot risk ceiling, never the dollar quantity. A
                # smaller adverse NAV still has to clear all of its own limits.
                ticket = replace(
                    ticket,
                    request=replace(
                        ticket.request,
                        target=D(reference["ceiling"]),
                        minimum=max(ticket.request.minimum, FLOOR * target),
                    ),
                )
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
            raise ResearchError(f"Admission cap violation at {t}: {projected}")
        sides = {1 if q > 0 else -1 for q in quantities.values() if q}
        for a, ticket in tickets.items():
            row, grant = rows[a], grants[a]
            row["allocated_risk"] = float(grant.risk)
            row["ceiling"] = str(grant.ceiling)
            row["reasons"] = list(grant.reasons)
            if pinned:
                row["reasons"] = list(dict.fromkeys(plans[t, a]["reasons"] + row["reasons"]))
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
            # At activation the first eligible bar's capacity uses only completed volume.
            # Do not replace a viable partial order: lifecycle owns its 3s cancel race.
            cap = tape.bar_capacity(
                sig.bar_idx + 1, lot=path.terms.lot, capacity_fraction=path.config.capacity_fraction
            )
            if not cap:
                # No first fill. At the next open a slice can still beat cancellation.
                cap = tape.bar_capacity(
                    sig.bar_idx + 2,
                    lot=path.terms.lot,
                    capacity_fraction=path.config.capacity_fraction,
                )
            if cap * ticket.unit < FLOOR * spec.per_trade_risk * nav / (2 if row["half"] else 1):
                row["reasons"].append("CAPACITY")
                continue
            ep = ticket.price(tape, qty)
            if (
                ep.unresolved_tail
                or ep.resolution_ms >= DEV_CUTOFF_MS
                or ep.resolution_ms - t > PURGE_72H_MS
                or ep.exit_reason == "FORCED"
            ):
                raise ResearchError(f"Unsafe execution tail {a} {t}")
            tr = Trade(ticket, ep, _postings(ticket, ep, start_ms, tape))
            busy[a] = tr
            for j, (at, dc, dq) in enumerate(tr.postings):
                heappush(events, (at, a, j, dc, dq))
            trades.append(tr)
            if ep.filled_qty < qty:
                row["reasons"].append("CAPACITY")
            if ep.filled:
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
        raise ResearchError("Shared cash conservation failed")
    # Exclude unused purge-buffer days from daily risk statistics. Retain
    # settlement-only days if a future sleeve actually needs them.
    last = max((tr.episode.resolution_ms for tr in trades), default=start_ms)
    if last < OOS_72H_FULL_DAY_END_EXCL_MS:
        bars = min(bars, (OOS_72H_FULL_DAY_END_EXCL_MS - start_ms) // MS_5M)
    result = PortfolioResult(trades, decisions, cash, start_ms, bars)
    if pinned is not None and result.actions() != pinned.actions():
        raise ResearchError("Pinned calendar infeasible under adverse constraints")
    return result
