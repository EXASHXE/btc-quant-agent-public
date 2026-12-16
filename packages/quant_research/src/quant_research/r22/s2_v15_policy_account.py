"""NAV-sized X0 replay on the original DEV tape, gated by shared fixed-budget parity."""

from decimal import Decimal as D

import numpy as np

from .._common import ZERO, exact
from . import lifecycle as life
from .replay_adapter import apply_effective_order_filter
from .s2_h6_data import BAR, END, HOUR
from .s2_h6_paths import ACTIONS, COSTS, PRIORITY, dec
from .s2_mech_contracts import make_mech_path


class Replay:
    def __init__(self, asset, tape, data):
        self.path = make_mech_path(asset)
        self.t = tape
        self.d = data
        self.offsets = tape["time"].searchsorted(data["time"])
        self.execution = {c.name: c.to_lifecycle_execution() for c in COSTS}

    @exact
    def __call__(self, i, action, cost, nav, risk):
        t, d, path = self.t, self.d, self.path
        side, h = ACTIONS[action]
        origin = int(d["time"][i])
        start = int(self.offsets[i])
        ref = dec(d["prior_close"][i])
        raw = ref - side * D("1.5") * dec(d["atr_4h"][i])
        work = life._Account(nav, path.terms, self.execution[cost])
        stats = {
            "filled": False,
            "mark_gap_flag": False,
            "unresolved_tail": False,
            "turnover": ZERO,
            "margin_hours": ZERO,
            "funding": ZERO,
            "fees": ZERO,
            "impact": ZERO,
        }
        last = origin
        margin = ZERO

        def mark(k, field):
            value = t["m_" + field][k]
            if not np.isfinite(value):
                stats["mark_gap_flag"] = True
                value = t[field][k]
            return dec(value)

        def order(qty):
            return apply_effective_order_filter(
                instrument=path.asset,
                ts_ms=origin,
                raw_stop=raw,
                raw_qty=qty,
                ref_price=ref,
                side=side,
                base_terms=path.terms,
                schedule=path.filters,
            )

        prior = mark(start - 1, "close")
        stop, _ = order(path.terms.lot)
        quote, _ = self.execution["BASE_PROXY"].quote(ref, side)
        if (prior - stop) * side <= 0 or quote == stop:
            return dict(stats, resolution_ms=origin, net_usdt=ZERO)
        _, qty = order(min(risk / abs(quote - stop), nav * 3 / prior))
        if not qty:
            return dict(stats, resolution_ms=origin, net_usdt=ZERO)

        def advance(ts, key, obs, commands=()):
            nonlocal last, margin
            if ts >= END or ts < last:
                raise ValueError("Bad replay timestamp")
            row = life.Record(
                path.asset,
                f"{key}-{ts}",
                ts,
                ts,
                obs,
                "V15-X0",
                quality="CERTIFIED_DEV_SCENARIO",
                allow_decision=bool(commands),
            )
            step = work.advance(row, lambda *_: commands, PRIORITY)
            stats["margin_hours"] += margin * (ts - last) / HOUR
            last, margin = ts, step.state.margin
            used = ZERO
            for p in step.postings:
                if p.phase == "FUNDING":
                    stats["funding"] += p.funding
                elif p.phase != "MARK":
                    stats["filled"] |= p.phase == "OPEN"
                    stats["turnover"] += abs(p.delta * p.price)
                    stats["impact"] += p.delta * (p.price - p.reference)
                    stats["fees"] += p.fee
                    if p.phase != "FORCED":
                        used += abs(p.delta)
            return used

        advance(origin, "signal", life.Observation(prior), [life.Intent("in", side * qty, stop)])
        first = start + 1
        j = int(t["ft"].searchsorted(origin, side="right"))
        lot = path.terms.lot
        for k in range(first, len(t["time"])):
            if not work.orders and not work.quantity:
                break
            ts = int(t["time"][k])
            if ts + BAR >= END or ts > origin + d["contract_ms"]:
                stats["unresolved_tail"] = True
                break
            capacity = (dec(t["volume"][k - 1]) / 10 // lot) * lot
            while j < len(t["ft"]) and t["ft"][j] < ts:
                advance(
                    int(t["ft"][j]),
                    "funding",
                    life.Observation(mark(k - 1, "close"), rate=dec(t["f_funding_rate"][j])),
                )
                j += 1
            rate = None
            if j < len(t["ft"]) and t["ft"][j] == ts:
                rate = dec(t["f_funding_rate"][j])
                j += 1
            # The current bar's final volume is not known at this open.
            trade = dec(t["open"][k])
            capacity -= advance(
                ts,
                "open",
                life.Observation(
                    mark(k, "open"),
                    trade,
                    capacity,
                    rate=rate,
                    sequence=PRIORITY if rate is not None else None,
                ),
            )
            if not work.quantity and not work.orders:
                break
            while j < len(t["ft"]) and t["ft"][j] < ts + BAR:
                advance(
                    int(t["ft"][j]),
                    "funding",
                    life.Observation(mark(k - 1, "close"), rate=dec(t["f_funding_rate"][j])),
                )
                j += 1
            for field in ("low", "high"):
                obs = life.Observation(
                    mark(k, field),
                    capacity=capacity,
                    allow_discretionary=False,
                    **{"protective_" + field: dec(t[field][k])},
                )
                capacity -= advance(ts + BAR, field, obs)
                if not work.quantity and not work.orders:
                    break
            commands = []
            if k == first and "in" in work.orders:
                commands.append(life.Cancel("in"))
            if ts + BAR == origin + h * HOUR and work.quantity and not work.triggered:
                commands.append(life.Intent("out", -work.quantity))
            advance(ts + BAR, "close", life.Observation(mark(k, "close")), commands)
        stats["unresolved_tail"] |= bool(work.quantity or work.orders)
        return dict(stats, resolution_ms=last, net_usdt=work.cash - nav)

    def verify(self):
        """Fail closed before accepting any independent account economics."""
        d = self.d
        for action in (2, 3, 6, 7):
            eligible = np.flatnonzero(
                d["valid"] & d["feasible"][:, action] & ~d["unresolved_tail"][:, action]
            )
            if not len(eligible):
                raise ValueError("No X0 parity sample")
            for i in eligible[np.linspace(0, len(eligible) - 1, 16, dtype=int)]:
                for cost, key in [("BASE_PROXY", "base_net_r"), ("ADVERSE_PROXY", "adverse_net_r")]:
                    result = self(i, action, cost, D(10000), D(100))
                    if result["unresolved_tail"] or result["filled"] != d["filled"][i, action]:
                        raise ValueError("Shared X0 fill mismatch")
                    np.testing.assert_allclose(
                        float(result["net_usdt"]) / 100, d[key][i, action], atol=1e-10, rtol=0
                    )
                    if (
                        cost == "BASE_PROXY"
                        and result["resolution_ms"] != d["resolution_ms"][i, action]
                    ):
                        raise ValueError("Shared X0 timing mismatch")
