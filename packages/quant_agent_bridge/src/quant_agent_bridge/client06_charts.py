"""Native charts sourced from the Bridge's authoritative display projections."""

from decimal import Decimal, localcontext
from itertools import pairwise

from .unified_opportunity_view import _parse_decimal

_COLORS = {"risk": "#CB4B58", "reward": "#258553", "neutral": "#778392", "mark": "#477EC4"}
_PRICE_SOURCES = {"MARK_PRICE": "标记价", "QUOTE_MID": "报价中值", "QUOTE_BID": "买一报价"}


def chart(spec, *, ratio="2:1"):
    return {"tag": "chart", "aspect_ratio": ratio, "preview": False, "chart_spec": spec}


def signed_bars(rows, *, symmetric=False):
    """Use a common zero and one linear scale for this set of signed differences."""
    values = [value for _, value, _ in rows]
    if symmetric:
        edge = max(map(abs, values)) or Decimal(1)
        lo, hi = -edge, edge
    else:
        lo, hi = min(Decimal(0), *values), max(Decimal(0), *values)
    # Leave breathing room at both price-axis endpoints, including zero.
    # Exit scenario charts retain their published symmetric scale.
    if not symmetric:
        with localcontext() as ctx:
            ctx.prec = 240
            inset = (hi - lo) * Decimal("0.10") or Decimal(1)
            lo, hi = lo - inset, hi + inset
    return chart({
        "type": "bar", "stack": not symmetric, "direction": "horizontal", "xField": "value", "yField": "level",
        "seriesField": "role",
        "data": {"values": [{"level": label, "value": float(value), "role": role}
                            for label, value, role in rows]},
        "axes": [{"orient": "bottom", "type": "linear", "min": float(lo), "max": float(hi),
                  "nice": False, "zero": True}, {"orient": "left", "type": "band"}],
        "legends": {"visible": False},
        "color": {"type": "ordinal", "domain": list(_COLORS), "range": list(_COLORS.values())},
    }, ratio="4:3")


def price_levels(view):
    """Return exact price levels in ascending market price, and plot only coherent plans."""
    if view.market_status != "EXECUTABLE" or view.is_terminal:
        return (), None
    reference, stop, low, high = (_parse_decimal(raw) for raw in
                                  (view.entry_reference, view.hard_stop, view.entry_low, view.entry_high))
    targets = [(target.label, _parse_decimal(target.price)) for target in view.targets]
    available = [(label, price) for label, price in targets if price is not None]
    levels = [("止损", stop, "risk"), ("参考价", reference, "neutral")]
    if low is not None and high is not None and low == high:
        levels.append(("入场位", low, "neutral"))
    else:
        levels.extend([("入场下沿", low, "neutral"), ("入场上沿", high, "neutral")])
    levels.extend((label, price, "reward") for label, price in available)
    mark = _parse_decimal(view.market_state.mark_price)
    current_label = _PRICE_SOURCES.get(view.market_state.price_source, "快照价")
    if mark is not None and mark > 0:
        levels.append((current_label, mark, "mark"))
    levels = sorted((row for row in levels if row[1] is not None), key=lambda row: row[1])

    if (view.direction not in ("LONG", "SHORT") or reference is None or stop is None
            or not 1 <= len(available) <= 3 or len(targets) > 3
            or any(price <= 0 or not -30 <= price.adjusted() <= 30 for _, price, _ in levels)
            or (low is not None and high is not None and low > high)):
        return levels, None
    planned = [pv for pv in (reference, low, high) if pv is not None]
    target_prices = [price for _, price in available]
    if [label for label, _ in available] != [f"TP{i}" for i in range(1, len(available) + 1)]:
        return levels, None
    direction = 1 if view.direction == "LONG" else -1
    # An unpublished suffix is allowed. Stop and targets must clear the whole
    # entry band as well as the modeled reference, which can include friction.
    if direction == 1:
        ordered = [stop, min(planned)], [max(planned), *target_prices]
    else:
        ordered = [max(planned), stop], [*reversed(target_prices), min(planned)]
    if any(a >= b for seq in ordered for a, b in pairwise(seq)):
        return levels, None

    with localcontext() as ctx:
        ctx.prec = 240
        differences = [(label, price - reference, role) for label, price, role in levels]
    if len({float(value) for _, value, _ in differences}) != len({price for _, price, _ in levels}):
        return levels, None
    return levels, signed_bars(differences)


def scenario_chart(scenarios):
    return signed_bars([
        (str(index), net, "risk" if net < 0 else "reward" if net > 0 else "neutral")
        for index, (_, _, net) in enumerate(scenarios, 1)
    ], symmetric=True)
