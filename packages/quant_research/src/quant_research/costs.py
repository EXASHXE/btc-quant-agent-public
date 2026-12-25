"""Adverse simulated fills, fee schedules and signed historical funding cash flows."""

from dataclasses import dataclass
from decimal import Decimal

from ._common import D, ResearchError, decimal, exact

BPS = D(10_000)


@dataclass(frozen=True, slots=True)
class CostModel:
    maker_fee: Decimal = Decimal("0.0002")
    taker_fee: Decimal = Decimal("0.0005")
    entry_slippage_bps: Decimal = Decimal(2)
    exit_slippage_bps: Decimal = Decimal(2)
    entry_liquidity: str = "TAKER"
    target_liquidity: str = "MAKER"
    exit_liquidity: str = "TAKER"

    def __post_init__(self):
        for name in ("maker_fee", "taker_fee", "entry_slippage_bps", "exit_slippage_bps"):
            object.__setattr__(self, name, decimal(getattr(self, name)))
        if not (-1 < self.maker_fee < 1 and 0 <= self.taker_fee < 1):
            raise ResearchError("Invalid maker or taker fee rate")
        if not all(0 <= value < BPS for value in (self.entry_slippage_bps, self.exit_slippage_bps)):
            raise ResearchError("Invalid slippage bps")
        if any(
            value not in {"MAKER", "TAKER"}
            for value in (self.entry_liquidity, self.target_liquidity, self.exit_liquidity)
        ):
            raise ResearchError("Invalid execution liquidity role")

    def fee_rate(self, liquidity):
        return self.maker_fee if liquidity == "MAKER" else self.taker_fee


@dataclass(frozen=True, slots=True)
class Fill:
    time_ms: int
    reason: str
    quantity: Decimal
    reference_price: Decimal
    price: Decimal
    fee: Decimal
    slippage: Decimal
    liquidity: str


@dataclass(frozen=True, slots=True)
class FundingCashflow:
    time_ms: int
    quantity: Decimal
    rate: Decimal
    mark_price: Decimal
    mark_basis: str
    cashflow: Decimal


@exact
def fill(
    cost: CostModel, *, time_ms, sign, quantity, reference_price, reason, entry=False, target=False
) -> Fill:
    liquidity = (
        cost.entry_liquidity
        if entry
        else (cost.target_liquidity if target else cost.exit_liquidity)
    )
    bps = cost.entry_slippage_bps if entry else cost.exit_slippage_bps
    direction = sign if entry else -sign
    price = reference_price * (1 + direction * bps / BPS)
    return Fill(
        time_ms,
        reason,
        quantity,
        reference_price,
        price,
        quantity * price * cost.fee_rate(liquidity),
        quantity * abs(price - reference_price),
        liquidity,
    )


@exact
def funding_cashflow(
    record, *, sign, quantity, last_closed_price, multiplier=Decimal(1)
) -> FundingCashflow:
    mark = record.mark_price if record.mark_price is not None else last_closed_price
    if mark is None or mark <= 0:
        raise ResearchError("No point-in-time price basis for historical funding")
    basis = "ARCHIVED_MARK" if record.mark_price is not None else "LAST_CLOSED_5M_PROXY"
    return FundingCashflow(
        record.funding_time_ms,
        quantity,
        record.rate,
        mark,
        basis,
        -sign * quantity * mark * record.rate * multiplier,
    )
