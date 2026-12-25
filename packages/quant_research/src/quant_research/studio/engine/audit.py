"""Reached-state exit pairs and conditional within-window diagnostics."""

from decimal import Decimal

import numpy as np

from ...step4.lanes.common.l3_simulator import (
    compute_deflated_sharpe_ratio,
    quantize_target,
    target_filter,
)
from ...step4.workbench.hygiene import daily_returns, moving_block_bootstrap, weekly_returns


def remainder(q, fraction, price, capacity, rule=None):
    target = q * (1 - fraction)
    if rule is not None:
        held = Decimal(f"{q:.12f}")
        tgt, ref, dust = quantize_target(held, Decimal(f"{target:.12f}"), price, rule)
        if dust and rule.dust_policy != "close_residual_to_zero":
            raise ValueError("dust rejected")
        tgt = Decimal(0) if dust else tgt
        skipped = target_filter(held, tgt, ref, rule)
        if skipped and skipped != "rounded_to_zero_delta":
            raise ValueError(skipped)
        target = float(tgt)
    if abs(q - target) > capacity + 1e-12:
        raise ValueError("infeasible pair")
    return target


def exit_pairs(result, prepared, cost=10.0, ages=(24, 48, 72, 96, 120)):
    """Hold the observed continuation fixed. Reject both actions if either cannot fill."""
    rows = []
    if result.fills.empty:
        return rows
    fills = result.fills
    exits = {(f.cohort_id, f.fill_ms): f.fill_price for f in fills.itertuples()}
    entries = {f.cohort_id: f for f in fills.itertuples() if f.action in ("enter", "reverse_open")}
    for ep in result.episodes.itertuples():
        f = entries.get(ep.cohort_id)
        if f is None or ep.exit_ms is None:
            continue
        end = f.decision_ms + 168 * 3600000 + 300000
        if end - 300000 >= prepared["authorized_end_ms"] - 4 * 3600000 or ep.exit_ms > end:
            continue
        sym = f.symbol
        idx = prepared["prepared_tape"]._tables["perp", sym][1]
        final = idx.get(end)
        ledger = prepared["funding_by_symbol"][sym]
        if (
            not final
            or final["volume"] <= 0
            or not ledger.validate_exposure_interval(f.fill_ms, end)[0]
        ):
            continue
        exit_px = exits.get((f.cohort_id, ep.exit_ms))
        if exit_px is None:
            continue
        q = f.post_fill_units
        for age in ages:
            decision = f.decision_ms + age * 3600000
            slot = decision + 300000
            if slot >= ep.exit_ms:
                continue
            item = {"cohort": ep.cohort_id, "decision_ms": decision, "age_h": age, "symbol": sym}
            bar = idx.get(slot)
            ref = idx.price(decision)
            rule = None
            if result.account_mode == "EXECUTION":
                rule = prepared["rule_schedule"].rule_at(sym, slot, asof_ms=decision)
                if rule is None:
                    rows.append(dict(item, invalid="missing_rule"))
                    continue
            if (
                not bar
                or not ref
                or bar["_is_duplicate"]
                or not bar["_clock_valid"]
                or not np.isfinite([bar["open"], bar["volume"]]).all()
                or min(bar["open"], bar["volume"]) <= 0
            ):
                rows.append(dict(item, invalid="missing_slot"))
                continue
            try:
                targets = [remainder(q, x, ref, bar["volume"] * 0.01, rule) for x in (0.5, 1.0)]
            except ValueError as exc:
                rows.append(dict(item, invalid=str(exc)))
                continue
            fund = sum(
                ledger.cashflow_for_event(ev, signed_pre_fill_units=1.0)
                for ev in ledger.settlements_in(slot, ep.exit_ms)
            )

            def wealth(left, q=q, px=bar["open"], exit_px=exit_px, fund=fund):
                return (
                    left * (exit_px - px + fund)
                    - (abs(q - left) * px + abs(left) * exit_px) * cost / 1e4
                )

            let = wealth(q)
            trim, flat = [1e4 * (wealth(x) - let) / (abs(q) * f.fill_price) for x in targets]
            rows.append(dict(item, trim_units=targets[0], trim_bp=trim, exit_bp=flat))
    return rows


def statistics(res, trials=None):
    daily = daily_returns(res.hourly_mtm)
    weekly = weekly_returns(daily)
    stats = {
        "daily": dict(zip(daily.index.strftime("%Y-%m-%d"), daily.tolist(), strict=True)),
        "weekly": dict(zip(weekly.index.strftime("%Y-%m-%d"), weekly.tolist(), strict=True)),
        "conditional_dsr": None,
        "trials": trials,
    }
    if trials and len(daily) > 3 and daily.std() > 0:
        stats["conditional_dsr"] = compute_deflated_sharpe_ratio(
            daily.mean() / daily.std(),
            n_obs=len(daily),
            n_trials=trials,
            skew=daily.skew(),
            excess_kurtosis=daily.kurt(),
        )["dsr"]
    stats["block_mean_p05_p95"] = {
        str(n): np.quantile(
            moving_block_bootstrap([daily], block=n, draws=2500, seed=42017 + n), [0.05, 0.95]
        ).tolist()
        for n in (28, 56)
        if len(daily) >= n
    }
    return stats
