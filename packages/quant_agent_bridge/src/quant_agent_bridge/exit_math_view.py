"""Verify display-only R against the source plan, without changing Frozen B2."""

from dataclasses import dataclass
from decimal import Decimal, localcontext

from quant_core.risk_v1 import path_net, round_grid


@dataclass(frozen=True, slots=True)
class ExitMathView:
    targets: tuple[tuple[str, Decimal, Decimal], ...]
    scenarios: tuple[tuple[str, Decimal, Decimal], ...]
    basis_note: str
    verified: bool = False


def _decimal(value):
    if type(value) not in (str, int, Decimal):
        raise ValueError
    result = Decimal(value)
    if not result.is_finite() or abs(result.adjusted()) > 70 or len(result.as_tuple().digits) > 100:
        raise ValueError
    return result


def _matches(raw, calculated):
    value = _decimal(raw)
    return abs(value - calculated) <= Decimal("1e-25") * max(1, abs(calculated))


def verify_exit_math(plan, direction, fractions, *, simulation=False):
    """Use one pre-friction entry and one initial-risk denominator for both paths.

    B2 net cash comes from its actual modelled entry and exit fills. Gross cash
    uses the executable-side quote before entry friction and the original stop.
    Both divide by B2's modelled, after-cost stressed initial loss per base unit.
    """
    rejected = ExitMathView((), (), "R 口径未核验 · 仅列来源净 R")
    schema = plan.get("schema")
    illustrative = simulation and schema == "CLIENT05_ILLUSTRATIVE_COST_V1"
    if (schema != "B2_MARKET_PLAN_V1" and not illustrative) or direction not in ("LONG", "SHORT"):
        return rejected
    sign = 1 if direction == "LONG" else -1
    try:
        with localcontext() as ctx:
            ctx.prec = 240
            stop = _decimal(plan["hard_stop"])
            entry = _decimal(plan["entry_fill"])
            rows = plan["targets"]
            if not isinstance(rows, (list, tuple)) or not 1 <= len(rows) <= 3:
                return rejected
            if illustrative:
                best = entry
                risk = sign * (entry - stop)
                gross_stop = Decimal(-1)
                drag = _decimal(plan["illustrative_cost_r"])
                if drag < 0:
                    return rejected
                net_stop = gross_stop - drag
                note = f"演示口径 · 每条全仓路径假设成本 {drag}R；余仓按原止损"
            else:
                best = _decimal(plan["unrounded_market_side_price"])
                risk = _decimal(plan["unit_stop_loss_usdt"])
                fee = _decimal(plan["fee_rate_each_side"])
                funding = _decimal(plan["funding"]["stress_cost_usdt_per_base"])
                stressed = _decimal(plan["expected_stop_stress_fill"])
                slip = _decimal(plan["slippage_bps_each_side"]) / 10_000
                spread = _decimal(plan["spread_usdt"])
                tick = _decimal(plan["tick"])
                stress = _decimal(plan["stop_stress_usdt_per_base"])
                bid, ask = _decimal(plan["bid"]), _decimal(plan["ask"])
                funding_basis = _decimal(plan["funding"]["basis_usdt_per_base"])
                funding_rate = _decimal(plan["funding"]["adverse_rate_used"])
                crossings = plan["funding"]["modeled_crossings"]
                book = _decimal(plan.get("entry_reference_vwap") or best)
                book = sign * max(sign * book, sign * best)
                if (not 0 <= fee < 1 or not 0 <= slip < 1 or min(funding, spread, funding_rate) < 0
                        or min(tick, stress, bid, ask, funding_basis, stressed) <= 0
                        or not 0 <= crossings == int(crossings) or funding != funding_basis * funding_rate * crossings
                        or best != (ask if sign > 0 else bid) or spread != ask - bid
                        or entry != round_grid(book * (1 + sign * slip), tick, up=sign > 0)
                        or stressed != round_grid(stop - sign * (spread / 2 + stop * slip + stress), tick, up=sign < 0)
                        or not _matches(risk, -path_net(sign, entry, stressed, fee, funding))):
                    return rejected
                if risk <= 0:
                    return rejected
                net_stop = Decimal(-1)
                gross_stop = sign * (stop - best) / risk
                note = "同口径 R · 报价侧为共同起点，分母为压力止损净亏损；余仓使用原止损，净值计压力成交。资金费计压力成本，未计潜在返还。"
            if min(entry, best, stop, risk) <= 0 or sign * (best - stop) <= 0:
                return rejected
            targets = []
            last = entry
            for index, row in enumerate(rows, 1):
                label = row["label"]
                if label != f"TP{index}":
                    return rejected
                if row["price"] is None:
                    if row.get("net_r") is not None:
                        return rejected
                    continue
                price = _decimal(row["price"])
                gross = sign * (price - best) / risk
                if price <= 0 or sign * (price - last) <= 0 or index != len(targets) + 1:
                    return rejected
                last = price
                if illustrative:
                    net = gross - drag
                else:
                    fill = _decimal(row["exit_fill"])
                    if fill <= 0 or fill != round_grid(price - sign * (spread / 2 + price * slip), tick, up=sign < 0):
                        return rejected
                    cash = path_net(sign, entry, fill, fee, funding)
                    if not _matches(row.get("net_usdt_per_base"), cash):
                        return rejected
                    net = cash / risk
                if not _matches(row.get("net_r"), net):
                    return rejected
                targets.append((label, gross, net))

            scenarios = []
            labels = tuple(row["label"] for row in rows)
            if set(fractions) == set(labels):
                if any(not 0 < fractions[label] <= 1 for label in labels):
                    return rejected
                if not illustrative and tuple(fractions[label] for label in labels) != tuple(
                    _decimal(raw) for raw in plan["partial_exit_fractions"]
                ):
                    return ExitMathView(tuple(targets), (), note + " 减仓比例与来源不一致。", True)
                total = sum(fractions.values())
                if total != 1:
                    return ExitMathView(tuple(targets), (), note + " 未发布尾仓退出规则。", True)
                scenarios.append(("直接止损", gross_stop, net_stop))
                gross_sum = net_sum = closed = Decimal(0)
                for label, gross, net in targets:
                    frac = fractions[label]
                    closed += frac
                    gross_sum += frac * gross
                    net_sum += frac * net
                    remaining = 1 - closed
                    scenarios.append((f"{label} 后余仓止损" if remaining else "全部止盈",
                                      gross_sum + remaining * gross_stop, net_sum + remaining * net_stop))
                published = plan.get("conditional_paths")
                if not illustrative and (
                    not isinstance(published, (list, tuple))
                    or len(published) != len(scenarios)
                    or any(not _matches(row.get("net_r"), net)
                           for row, (_, _, net) in zip(published, scenarios, strict=True))
                ):
                    return ExitMathView(tuple(targets), (), note + " 全仓情景与来源无法核对。", True)
            return ExitMathView(tuple(targets), tuple(scenarios), note, True)
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        return rejected
