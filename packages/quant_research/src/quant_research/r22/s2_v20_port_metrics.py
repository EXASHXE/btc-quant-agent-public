"""MTM traces and fixed DEV scorecard. Fractions throughout, positive drawdowns."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from math import sqrt

import numpy as np

from .._common import ResearchError
from .s2_v15_exec_contracts import MS_4H, MS_5M, MS_DAY
from .s2_v15_exec_tape import to_dec
from .s2_v15_short72_contracts import OOS_72H_FULL_DAY_END_EXCL_MS
from .s2_v20_port_engine import CLOSE, INITIAL, PHASES, PortfolioResult

CASH = float(INITIAL)


def _trace(result: PortfolioResult, tapes):
    """Vectorize quiet spans between postings. All assets use the same OHLC probe clock."""
    n = result.bars * PHASES
    # Off-grid settlement observes the previous close before the low/high probes.
    # A bar with no such record simply repeats its open.
    settlement_marks = {}
    for a, tape in tapes.items():
        marks = np.where(tape.mark_valid, tape.m_open, tape.open)
        k = (tape.ft[tape.ft % MS_5M != 0] - tape.first_open_ms) // MS_5M
        k = k[(k > 0) & (k < tape.n_bars)]
        marks[k] = np.where(tape.mark_valid[k - 1], tape.m_close[k - 1], tape.close[k - 1])
        settlement_marks[a] = marks
    cash = np.zeros(n)
    value = np.zeros(n)
    leverage = np.zeros(n)
    signed = np.zeros(n)
    gross = np.zeros(n)
    count = np.zeros(n, dtype=np.int8)
    changes, gross_delta, signed_delta, notional_delta = Counter(), Counter(), Counter(), Counter()
    for trade in result.trades:
        ticket = trade.ticket
        tape = tapes[ticket.path.asset]
        origin = tape.bar_index_for_open(result.start_ms)
        settlements = settlement_marks[ticket.path.asset]
        q = 0.0
        for i, (slot, dc, dq) in enumerate(trade.postings):
            cash[slot] += float(dc)
            k = origin + slot // PHASES
            field = ("open", None, "low", "high", "close")[slot % PHASES]
            mark = (
                tape.mark_price(k, field, allow_perp_proxy=True)
                if field
                else to_dec(settlements[k])
            )
            changes[slot] += float(dc + dq * mark)
            increase = abs(q + float(dq)) - abs(q)
            gross_delta[slot] += increase * float(ticket.unit)
            signed_delta[slot] += float(dq * ticket.unit)
            notional_delta[slot] += increase * float(mark)
            q += float(dq)
            if abs(q) < 1e-10:
                q = 0.0
                continue
            end = trade.postings[i + 1][0]
            window = slice(k, origin + (end + PHASES - 1) // PHASES)
            marks = np.column_stack(
                [
                    settlements[window]
                    if f is None
                    else np.where(
                        tape.mark_valid[window],
                        getattr(tape, "m_" + f)[window],
                        getattr(tape, f)[window],
                    )
                    for f in ("open", None, "low", "high", "close")
                ]
            ).ravel()
            active = slice(slot, end)
            marked = q * marks[slot % PHASES : slot % PHASES + end - slot]
            value[active] += marked
            leverage[active] += np.abs(marked)
            risk = q * float(ticket.unit)
            gross[active] += abs(risk)
            signed[active] += risk
            count[active] += 1

    nav = CASH + np.cumsum(cash) + value
    if (
        not np.isfinite(nav).all()
        or np.any(nav <= 0)
        or not np.isclose(nav[-1], float(result.final_nav), rtol=1e-10)
    ):
        raise ResearchError("Invalid portfolio trace")
    for d in result.decisions:
        k = (d["ms"] - result.start_ms) // MS_5M * PHASES
        if abs((nav[k - 1] if k else CASH) - d["pre_nav"]) > 1e-6:
            raise ResearchError("Decision NAV differs from merged posting trace")
    # Include mark immediately before fills as well as settled NAV, without
    # inventing an ordering across simultaneous symbols.
    before = nav.copy()
    peaks = {"gross": 0.0, "net": 0.0, "leverage": 0.0}
    for i, change in changes.items():
        before[i] -= change
        pre_notional = leverage[i] - notional_delta[i]
        if before[i] <= pre_notional * 0.05:
            raise ResearchError("Shared maintenance breach before fill")
        peaks["gross"] = max(peaks["gross"], float((gross[i] - gross_delta[i]) / before[i]))
        peaks["net"] = max(peaks["net"], float(abs(signed[i] - signed_delta[i]) / before[i]))
        peaks["leverage"] = max(peaks["leverage"], float(pre_notional / before[i]))
    if np.any(nav <= leverage * 0.05):
        raise ResearchError("Shared maintenance breach")
    return nav, before, gross / nav, signed / nav, leverage / nav, count, peaks


def drawdown(nav, before, initial):
    peak = np.maximum.accumulate(np.maximum(nav, before))
    np.maximum(peak, initial, out=peak)
    return float(max((1 - nav / peak).max(), (1 - before / peak).max()))


def economics(episodes, committed):
    fills = [ep for ep in episodes if ep.filled]
    totals = {
        field: float(sum(getattr(ep, field) for ep in fills))
        for field in (
            "gross_usdt",
            "impact_usdt",
            "fees_usdt",
            "funding_usdt",
            "turnover_usdt",
            "net_usdt",
        )
    }
    return dict(
        **totals,
        trades=len(fills),
        win_rate=sum(e.net_usdt > 0 for e in fills) / len(fills) if fills else None,
        committed_risk_usdt=float(committed),
        realized_r=totals["net_usdt"] / float(committed) if committed else None,
        exits=dict(Counter(e.exit_reason for e in fills)),
        exposed_trades=sum(e.mark_gap_exposed for e in fills),
    )


def score(result, tapes, spec=None):
    nav, before, gross, signed, lev, count, pre = _trace(result, tapes)
    # A 00:00 close belongs to the just-completed UTC day. Never take the next open.
    days = (result.start_ms + np.arange(result.bars) * MS_5M) // MS_DAY
    idx = np.r_[np.flatnonzero(np.diff(days)), result.bars - 1] * PHASES + CLOSE
    daily = nav[idx]
    rets = daily / np.r_[CASH, daily[:-1]] - 1
    dd = 1 - daily / np.maximum.accumulate(np.maximum(CASH, daily))
    curves = []
    yearly, weekly = {}, {}
    last, opening = 0, CASH
    for j, i in enumerate(idx):
        day = int(days[i // PHASES])
        date = datetime.fromtimestamp(day * 86400, UTC).date()
        curves.append(
            {
                "date": date.isoformat(),
                "settlement_tail": day * MS_DAY >= OOS_72H_FULL_DAY_END_EXCL_MS,
                "nav": float(daily[j]),
                "daily_return": float(rets[j]),
                "drawdown": float(dd[j]),
                "gross_risk": float(gross[i]),
                "net_risk": float(abs(signed[i])),
                "signed_risk": float(signed[i]),
                "leverage": float(lev[i]),
                "slots": int(count[i]),
            }
        )
        weekly[day // 7] = weekly.get(day // 7, 1.0) * (1 + rets[j])
        if (date.month, date.day) == (12, 31) or j == len(idx) - 1:
            year = "2026_stub" if date.year == 2026 else str(date.year)
            yearly[year] = {
                "net_return": float(daily[j] / opening - 1),
                "max_dd": drawdown(nav[last : i + 1], before[last : i + 1], opening),
            }
            last, opening = i + 1, daily[j]
    total = float(result.final_nav / INITIAL)
    max_dd = drawdown(nav, before, CASH)
    best = max(weekly, key=weekly.get)
    down = np.sqrt(np.mean(np.minimum(0, rets) ** 2))
    vol = np.std(rets, ddof=1) if len(rets) > 1 else 0
    stats = economics([t.episode for t in result.trades], sum(t.committed for t in result.trades))
    slots = np.bincount(count[CLOSE::PHASES], minlength=4)
    rows = result.decisions
    stats.update(
        final_nav=float(result.final_nav),
        net_return=total - 1,
        cagr=total ** (365 / len(idx)) - 1,
        max_dd=max_dd,
        daily_max_dd=float(dd.max()),
        return_over_dd=(total - 1) / max_dd if max_dd else None,
        annual=yearly,
        sharpe=float(sqrt(365) * rets.mean() / vol) if vol else None,
        sortino=float(sqrt(365) * rets.mean() / down) if down else None,
        lbwo=float(total / weekly[best] - 1),
        best_week_id=best,
        best_week_return=float(weekly[best] - 1),
        peak_gross_risk=max(pre["gross"], float(gross.max())),
        peak_net_risk=max(pre["net"], float(np.abs(signed).max())),
        peak_leverage=max(pre["leverage"], float(lev.max())),
        peak_at_order={
            k: max((d.get("order_" + k, 0) for d in rows), default=0)
            for k in ("gross", "net", "leverage")
        },
        admission_breaches=0,
        concurrency_5m={str(k): int(n) for k, n in enumerate(slots)},
        concurrency_fraction={str(k): float(n / slots.sum()) for k, n in enumerate(slots)},
        signals=len(rows),
        status=dict(Counter(d["status"] for d in rows)),
        half_risk_fills=sum(d["half"] and d["status"] != "BLOCKED" for d in rows),
        simultaneous_fills=sum(d.get("simultaneous", 0) > 1 for d in rows),
        hedged_third=sum(d.get("hedged_third", False) for d in rows),
        hedged_third_clocks=len({d["ms"] for d in rows if d.get("hedged_third")}),
        mixed_three_slot_bars=int(
            np.sum(((count == 3) & (np.abs(signed) + 1e-12 < gross))[CLOSE::PHASES])
        ),
        max_resolution_ms=max((t.episode.resolution_ms for t in result.trades), default=None),
        max_elapsed_ms=max(
            (t.episode.resolution_ms - t.episode.decision_ms for t in result.trades), default=None
        ),
        unresolved=sum(t.episode.unresolved_tail for t in result.trades),
    )
    if spec:
        # Completed 4H closes, before any new order. Passive drift is observable
        # even without a new signal and does not trigger a discretionary resize.
        step = MS_4H // MS_5M * PHASES
        stop = (OOS_72H_FULL_DAY_END_EXCL_MS - result.start_ms) // MS_5M * PHASES
        clocks = slice(step - 1, stop - 1, step)
        stats["passive_over_cap_clocks"] = {
            "gross": int(np.sum(gross[clocks] > float(spec.sleeve_a_gross_cap))),
            "net": int(np.sum(np.abs(signed[clocks]) > float(spec.net_same_dir_cap))),
            "leverage": int(np.sum(lev[clocks] > float(spec.max_gross_leverage))),
        }
    for status in ("BLOCKED", "CLIPPED"):
        subset = [d for d in rows if d["status"] == status]
        stats[status.lower()] = {
            "count": len(subset),
            "by_reason": dict(Counter(code for d in subset for code in d["reasons"])),
            "by_asset": dict(Counter(d["asset"] for d in subset)),
        }
    return stats, curves


def p1_gates(parent, child):
    """Gates 1/2 retain both cost views. Gates 3/4 are adverse only."""
    checks = {}
    years = ("2023", "2024", "2025")

    def compound(annual):
        return float(np.prod([1 + annual[y]["net_return"] for y in years]) - 1)

    for cost in ("BASE_PROXY", "ADVERSE_PROXY"):
        old, new = parent[cost]["annual"], child[cost]["annual"]
        diff = {y: 100 * (new[y]["net_return"] - old[y]["net_return"]) for y in years}
        retention = compound(new) / compound(old) if compound(old) > 0 else None
        checks[cost] = {
            "annual_delta_pp": diff,
            "retention": retention,
            "gate1": min(diff.values()) >= -5 - 1e-10,
            "gate2": retention is not None and retention >= 0.90 - 1e-12,
        }
    old, new = parent["ADVERSE_PROXY"], child["ADVERSE_PROXY"]
    ratio = old["return_over_dd"]
    lift = (
        new["return_over_dd"] / ratio - 1
        if ratio and ratio > 0 and new["return_over_dd"] is not None
        else None
    )
    stub = old["annual"]["2026_stub"]["max_dd"]
    cut = 1 - new["annual"]["2026_stub"]["max_dd"] / stub if stub else None
    flags = [all(c[k] for c in checks.values()) for k in ("gate1", "gate2")] + [
        lift is not None and lift >= 0.10 - 1e-12,
        cut is not None and cut >= 0.15 - 1e-12,
    ]
    return {
        "costs": checks,
        "adverse_ratio_lift": lift,
        "adverse_stub_dd_cut": cut,
        "passed": flags,
        "verdict": "KEEP_P1" if all(flags) else "KILL_P1",
    }
