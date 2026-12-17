"""Order-independent admission on one marked NAV. All constraints are in NAV units."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .._common import ZERO, D, ResearchError, decimal, exact

FLOOR = D("0.25")
MAX_LEV = D(5)


@dataclass(frozen=True)
class PortfolioRiskSpec:
    per_trade_risk: Decimal
    sleeve_a_gross_cap: Decimal
    combined_ab_gross_cap: Decimal
    net_same_dir_cap: Decimal
    max_gross_leverage: Decimal = MAX_LEV

    def __post_init__(self):
        if any(decimal(v) <= ZERO for v in vars(self).values()) or not (
            self.per_trade_risk <= self.sleeve_a_gross_cap <= self.combined_ab_gross_cap
        ):
            raise ResearchError("Invalid portfolio limits")


TIERS = {
    "PORT_AGG_75": PortfolioRiskSpec(D(".025"), D(".075"), D(".125"), D(".075")),
    "PORT_NET_50": PortfolioRiskSpec(D(".025"), D(".075"), D(".125"), D(".05")),
    "PORT_MOD_175": PortfolioRiskSpec(D(".0175"), D(".0525"), D(".0875"), D(".0525")),
    "PORT_GROSS_50": PortfolioRiskSpec(D(".025"), D(".05"), D(".10"), D(".05")),
}
PRIMARY = ("PORT_AGG_75", "PORT_NET_50", "PORT_MOD_175")


@dataclass(frozen=True)
class Exposure:
    gross_a: Decimal = ZERO
    gross: Decimal = ZERO
    signed: Decimal = ZERO
    leverage: Decimal = ZERO


@dataclass(frozen=True)
class Request:
    side: int
    target: Decimal
    leverage_per_risk: Decimal
    sleeve: str = "A"
    # Smallest risk increment after effective-dated lot rounding, and minimum order.
    step: Decimal = ZERO
    minimum: Decimal = ZERO


@dataclass(frozen=True)
class Allocation:
    risk: Decimal
    reasons: tuple[str, ...] = ()
    ceiling: Decimal = ZERO  # before lot rounding, for the paired cost path


@exact
def allocate_batch(
    limits: PortfolioRiskSpec, held: Exposure, requests: dict[str, Request]
) -> dict[str, Allocation]:
    """Pro-rate a simultaneous batch. Never charge a hedge against the crowded side.

    Remove nonviable tickets and recalculate headroom. A shrinking offset (including
    lot dust) can tighten the opposite side, so enforce signed risk after rounding.
    """
    pending = dict(sorted(requests.items()))
    for r in pending.values():
        if (
            r.side not in (-1, 1)
            or r.sleeve not in ("A", "B")
            or min(r.target, r.leverage_per_risk) <= ZERO
            or min(r.step, r.minimum) < ZERO
        ):
            raise ResearchError("Invalid risk request")
    out = {}
    while pending:
        risks = {a: r.target for a, r in pending.items()}
        reasons = {a: [] for a in pending}

        def scale(keys, room, demand, reason, risks=risks, reasons=reasons):
            if demand > max(room, ZERO) + D("1e-35"):
                ratio = max(room, ZERO) / demand
                for a in keys:
                    risks[a] *= ratio
                    reasons[a].append(reason)

        sleeve_a = [a for a, r in pending.items() if r.sleeve == "A"]
        scale(
            sleeve_a,
            limits.sleeve_a_gross_cap - held.gross_a,
            sum((risks[a] for a in sleeve_a), ZERO),
            "GROSS_CAP",
        )
        scale(pending, limits.combined_ab_gross_cap - held.gross, sum(risks.values()), "GROSS_CAP")
        scale(
            pending,
            limits.max_gross_leverage - held.leverage,
            sum(risks[a] * r.leverage_per_risk for a, r in pending.items()),
            "LEVERAGE_CAP",
        )

        def rounded(a, risks=risks):
            step = pending[a].step
            return (risks[a] // step) * step if step else risks[a]

        for side in (1, -1):
            same = [a for a, r in pending.items() if r.side == side]
            offset = sum(rounded(a) for a, r in pending.items() if r.side != side)
            scale(
                same,
                limits.net_same_dir_cap - side * held.signed + offset,
                sum(risks[a] for a in same),
                "NET_DIR_CAP",
            )

        failed = []
        for a, r in pending.items():
            if rounded(a) < max(FLOOR * r.target, r.minimum):
                out[a] = Allocation(ZERO, tuple(dict.fromkeys(reasons[a] or ["CAPACITY"])))
                failed.append(a)
        if failed:
            for a in failed:
                del pending[a]
            continue
        # Passive MTM drift can already exceed the cap. Never admit a batch
        # which would leave that breach unresolved.
        net = held.signed + sum(r.side * rounded(a) for a, r in pending.items())
        if abs(net) > limits.net_same_dir_cap + D("1e-32"):
            out.update({a: Allocation(ZERO, ("NET_DIR_CAP",)) for a in pending})
        else:
            out.update(
                {
                    a: Allocation(rounded(a), tuple(dict.fromkeys(reasons[a])), risks[a])
                    for a in pending
                }
            )
        break
    return out
