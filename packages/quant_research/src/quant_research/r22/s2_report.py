"""Shared S2 account results. Cohorts attribute closed P&L to the originating decision."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from .._common import DAY, HOUR, ZERO, D, exact
from .s2_sol import CAPITAL

SCHEMA = "r22.s2.account.v1"


@dataclass(frozen=True, slots=True)
class Trade:
    origin: int
    side: int
    regime: str
    pnl: Decimal
    planned: Decimal
    filled: Decimal
    hold_ms: int
    opened: int


def year(t):
    return datetime.fromtimestamp(t / 1000, UTC).year


def stats(trades):
    wins = [t.pnl for t in trades if t.pnl > 0]
    losses = [-t.pnl for t in trades if t.pnl < 0]
    gain, loss = sum(wins, ZERO), sum(losses, ZERO)
    n = len(trades)
    out = {
        "fills": n,
        "net_pnl": gain - loss,
        "return_contribution": (gain - loss) / CAPITAL,
        "win_rate": D(len(wins)) / n if n else None,
        "payoff": (gain / len(wins)) / (loss / len(losses)) if wins and losses else None,
        "profit_factor": gain / loss if loss else None,
        "mean_hold_ms": sum(t.hold_ms for t in trades) / n if n else None,
        "worst_trade": min((t.pnl for t in trades), default=None),
    }
    for basis in ("planned", "filled"):
        ratios = [t.pnl / getattr(t, basis) for t in trades if getattr(t, basis) > 0]
        out[basis + "_risk"] = sum((getattr(t, basis) for t in trades), ZERO)
        out[basis + "_r_count"] = len(ratios)
        out[basis + "_expectancy_r"] = sum(ratios, ZERO) / len(ratios) if ratios else None
    return out


@exact
def summary(
    lane,
    asset,
    policy,
    scenario,
    start,
    end,
    nav,
    daily,
    trades,
    dd,
    fees,
    impact,
    funding,
    capital_ms,
    counts,
    *,
    unsupported=None,
    flags=(),
    flat_days=None,
    peak_risk=None,
    **details,
):
    if unsupported is not None:
        nav = None
    groups = defaultdict(list)
    active = set()
    for t in trades:
        groups[year(t.origin), t.side, t.regime].append(t)
        if t.hold_ms > 0:
            active.update(range(t.opened // DAY, (t.opened + t.hold_ms - 1) // DAY + 1))
    days = D(end - start) / DAY
    growth = nav / CAPITAL - 1 if nav is not None else None
    annualized = (
        float(nav / CAPITAL) ** (365 / float(days)) - 1
        if days >= 365 and nav is not None and nav > 0 and not flags
        else None
    )
    daily_nav = []
    value = peak = CAPITAL
    recovery = underwater = 0
    yearly = {}
    for day in range(start // DAY, (end - 1) // DAY + 1):
        if nav is None or (day not in daily and value <= 0):
            break
        y = year(day * DAY)
        opening = yearly.setdefault(y, {"opening": value})["opening"]
        value = daily.get(day, value)
        yearly[y].update(closing=value, net_return=value / opening - 1 if opening > 0 else None)
        daily_nav.append([day, value])
        peak = max(peak, value)
        underwater = underwater + 1 if value < peak else 0
        recovery = max(recovery, underwater)
    return dict(
        schema=SCHEMA,
        lane=lane,
        asset=asset,
        policy=policy,
        scenario=scenario,
        start_ms=start,
        end_exclusive_ms=end,
        unsupported=unsupported,
        flags=list(flags),
        initial_nav=CAPITAL,
        final_nav=nav,
        net_return=growth,
        annualized=annualized,
        daily_nav=daily_nav,
        yearly_nav=yearly,
        flat_days=(
            flat_days if flat_days is not None else sum(d not in active for d, _ in daily_nav)
        )
        if nav is not None
        else None,
        max_drawdown=dd if nav is not None else None,
        underwater_days=recovery if nav is not None else None,
        unrecovered=bool(underwater) if nav is not None else None,
        fills_per_day=D(len(trades)) / days if nav is not None else None,
        counts=counts,
        fees=fees,
        impact=impact,
        funding=funding,
        capital_usdt_ms=capital_ms,
        gross_reference=nav - CAPITAL + fees + impact - funding if nav is not None else None,
        peak_risk=peak_risk,
        occupied_position_ms=sum(t.hold_ms for t in trades),
        trade_stats=stats(trades) if nav is not None else None,
        cohorts=[
            dict(year=y, side=s, regime=r, **stats(ts)) for (y, s, r), ts in sorted(groups.items())
        ]
        if nav is not None
        else [],
        **details,
    )


def bar_reports(suite):
    for pair in suite.scenarios:
        # Describe paired decision support without inferring a new market regime.
        declined = {
            e.episode_id: e.disposition
            for e in pair.candidate.episodes
            if e.disposition.startswith("DECLINED_SPOT")
        }
        for account, episodes in (
            (pair.candidate.account, pair.candidate.episodes),
            (pair.control.account, pair.control.episodes),
            (pair.cash_account, ()),
            (pair.passive_buy_hold_account, pair.passive_episodes),
        ):
            if account is None:
                continue
            a = account
            scenario = [
                a.cost_scenario,
                a.scenario,
                a.latency_activation_ms,
                a.intrabar_probe_order,
            ]
            trades = [
                Trade(
                    e.origin_time_ms,
                    e.direction,
                    declined.get(
                        e.episode_id,
                        "PASSIVE"
                        if a.policy_id.startswith("PASSIVE")
                        else "RECOVERY"
                        if a.instrument == "ETHUSDT"
                        else "BREAKOUT_CONFIRMATION",
                    ),
                    e.net_pnl,
                    e.r0_planned,
                    e.r_filled,
                    e.holding_time_ms,
                    e.entry_time_ms,
                )
                for e in episodes
                if e.entry_time_ms is not None
            ]
            nav = CAPITAL
            daily = {}
            for t, ret in a.daily_returns:
                nav *= 1 + ret
                daily[t // DAY] = nav
            flags = (
                ["unresolved_forced_or_terminal_capacity"] if a.capacity_overflow_unresolved else []
            )
            counts = dict(Counter(e.disposition for e in episodes))
            counts.update(
                nonfilled=a.nonfill_opportunities,
                displaced=a.displaced_opportunities,
                forced=a.forced_liquidations,
                filled=a.filled_episodes,
            )
            row = summary(
                "A",
                a.instrument,
                a.policy_id,
                scenario,
                a.calendar_start_ms,
                a.calendar_end_ms,
                a.final_nav,
                daily,
                trades,
                a.max_intraday_drawdown,
                a.fee_cost,
                a.spread_proxy_cost + a.slippage_cost + a.forced_gap_cost,
                a.funding_pnl,
                a.capital_time_usdt_days * DAY,
                counts,
                flat_days=a.flat_days,
                flags=flags,
                unsupported="exposed mark gap" if a.mark_gap_exposure_unresolved else None,
                peak_risk=a.max_peak_risk,
                spread=a.spread_proxy_cost,
                slippage=a.slippage_cost,
                forced_gap=a.forced_gap_cost,
                occupied_fraction=a.occupied_time_fraction,
            )
            if not episodes and a.filled_episodes:
                row.update(trade_stats=None, occupied_position_ms=None, fills_per_day=None)
            yield row


def learned_reports(result):
    calendar = result["calendar"]
    scenario = [result["scenario"], result["missing_r"]]
    regimes = {
        r["time"]: "OI_MISSING" if r["state"]["oi"] is None else "OI_PRESENT"
        for r in result["rows"]
    }
    unsupported_labels = result["protective_shortfalls"]
    for policy, a in result["accounts"].items():
        trades = [
            Trade(
                o["time"],
                o["side"],
                regimes[o["time"]],
                o["pnl"],
                o["planned"],
                o["filled"],
                o["release"] - o["first_fill"],
                o["first_fill"],
            )
            for o in a["orders"]
            if o["coins"]
        ]
        short = sum(bool(o["protective_capacity_shortfall"]) for o in a["orders"])
        counts = {
            "declined": sum(not r["actions"][policy] for r in result["rows"]),
            "displaced": len(a["displaced"]),
            "nonfilled": len(a["orders"]) - len(trades),
            "protective_shortfalls": short,
            "alternative_shortfalls": unsupported_labels,
        }
        yield summary(
            "B",
            result["asset"],
            policy,
            scenario,
            calendar[1],
            calendar[-1],
            a.get("nav"),
            dict(enumerate(a.get("daily_nav", ()), calendar[1] // DAY)),
            trades,
            a.get("max_drawdown"),
            a.get("fees"),
            a.get("impact"),
            a.get("funding"),
            a.get("capital_hours", ZERO) * HOUR,
            counts,
            unsupported=a["unsupported"],
            peak_risk=a.get("peak_risk"),
            flags=["lagged_capacity_stress_unsupported"]
            if short or (policy in ("learned", "matched") and unsupported_labels)
            else [],
            protective_liquidity="modeled full adverse fill",
        )


def oi_report(asset, policy, path, a, calendar):
    eps = a["episodes"]
    trades = [
        Trade(
            e.origin_ms,
            e.side,
            e.spot_regime,
            e.net_pnl,
            e.planned_risk,
            e.filled_risk,
            e.holding_ms,
            e.opened_ms,
        )
        for e in eps
        if e.opened_ms is not None and e.net_pnl is not None
    ]
    counts = dict(
        a["counters"],
        declined=sum(a["declines"].values()),
        displaced=a["displaced"],
        nonfilled=sum(not e.filled_qty for e in eps),
    )
    return summary(
        "D",
        asset,
        policy,
        path,
        calendar.active_start_ms,
        calendar.end_ms,
        a["nav"],
        a["daily"],
        trades,
        a["drawdown"],
        sum((e.fees for e in eps), ZERO),
        a["impact"],
        sum((e.funding for e in eps), ZERO),
        a["capital_ms"],
        counts,
        unsupported=a["unsupported"],
        peak_risk=max((e.peak_risk for e in eps), default=ZERO),
        flags=["unresolved_stop"] if counts.get("unresolved_crossings") else [],
    )


@exact
def sol_report(row, start, end):
    _, cost, path, arm, a = row
    counts = Counter()
    trades = []
    floor = False
    pnl = ZERO
    floor_skipped = 0
    peak = ZERO
    for t, event, *args in a["log"]:
        counts[event] += 1
        if event == "probe":
            origin = t
            regime = "FAILED" if args[1] else "ACCEPTED"
            floor = False
        elif event == "tick_floor":
            floor = True
            floor_skipped += int(args[2] > args[3])
        elif event == "plan":
            side, planned = args[1], args[-1]
        elif event == "filled_risk":
            filled = args[0]
            peak = max(peak, filled)
        elif event == "funding":
            if args[1]:
                pnl += args[0]
        elif event in ("open", "stop", "exit", "forced", "terminal"):
            delta, _, price, fee, qty = args
            if event == "open":
                pnl = ZERO
                opened = t
                frozen = (origin, side, regime + ("_TICK_FLOOR" if floor else ""), planned)
            pnl -= delta * price + fee
            if not qty:
                when, direction, bucket, risk = frozen
                trades.append(Trade(when, direction, bucket, pnl, risk, filled, t - opened, opened))
    counts.update(
        {
            "declined": sum(
                counts[k] for k in ("decline", "divergence", "infeasible", "unsupported")
            ),
            "nonfilled": counts["nonfill"] + counts["expired"],
            "tick_floor_over_margin": floor_skipped,
        }
    )
    if sum((t.pnl for t in trades), ZERO) != a["cash"] - CAPITAL:
        raise ArithmeticError("SOL episode reconciliation")
    return summary(
        "E",
        "SOLUSDT",
        arm,
        [cost, path],
        start,
        end,
        a["cash"],
        a["daily"],
        trades,
        a["drawdown"],
        a["fees"],
        a["friction"],
        a["funding"],
        a["margin_ms"],
        dict(counts),
        peak_risk=peak,
        peak_commitment=a["peak_commitment"],
        reserved_or_held_ms=a["occupied_ms"],
    )


def comparison(rows):
    """Rank within one scenario and calendar. Keep ties and withhold contaminated comparisons."""
    scores = {r["policy"]: r["net_return"] for r in rows}
    valid = all(not r["flags"] and r["unsupported"] is None for r in rows)
    ranks = (
        {k: 1 + sum(other > v for other in scores.values()) for k, v in scores.items()}
        if valid
        else None
    )
    return {
        "asset": rows[0]["asset"],
        "scenario": rows[0]["scenario"],
        "start": rows[0]["start_ms"],
        "end": rows[0]["end_exclusive_ms"],
        "returns": scores,
        "ranks": ranks,
    }
