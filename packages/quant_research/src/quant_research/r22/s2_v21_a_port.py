"""V21-A-PORT: Exact 5m Decimal shared-margin survival replay (Batch-Weight + DD-Throttle).

Strict causality invariants:
  - Pre-admission ``same_side_batch`` counts raw signals firing at decision clock ``t_0`` with
    the identical ``side`` (never post-fill ``filled_batch`` / ``simultaneous``).
  - ``DD-Throttle`` tracks running HWM strictly from completed 4H-close marked NAV (never
    intrabar high/low probes), halves new order target risk when ``1 - pre_nav / hwm >= threshold``
    (``threshold in {0.15, 0.20}``), recovers to ``1.0`` only when ``pre_nav >= hwm`` (new HWM),
    and never force-closes or resizes existing positions.
  - Under paired ``ADVERSE_PROXY``, ``DD-Throttle`` evaluates strictly on the adverse path's own
    causal 4H-close equity curve while preserving zero entry/exit decision flips against BASE.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from heapq import heappop, heappush
from typing import Any

import numpy as np

from .._common import ZERO, D, ResearchError, exact
from .s2_v15_exec_contracts import (
    DEV_CUTOFF_MS,
    MS_4H,
    MS_5M,
    OOS_START_MS,
)
from .s2_v15_exec_kernel import L3Signal
from .s2_v15_exec_tape import Tape5m
from .s2_v15_short72_contracts import (
    ASSETS,
    COSTS,
    OOS_72H_FULL_DAY_END_EXCL_MS,
    PURGE_72H_MS,
    X3_PROT_72H_EXT,
    make_short72_paths,
)
from .s2_v15_short72_exec import assert_short72_episode_parity
from .s2_v20_port_engine import (
    INITIAL,
    PHASES,
    PortfolioResult,
    Trade,
    _postings,
    prepare,
)
from .s2_v20_port_metrics import score
from .s2_v20_port_risk import FLOOR, TIERS, Exposure, PortfolioRiskSpec, allocate_batch
from .s2_v20_port_study import _key

BASE, ADV = COSTS
_HALF = D("0.5")
_ONE = D("1")
_PERIODS = ("2023", "2024", "2025", "2026_stub")


@dataclass(frozen=True)
class SurvivalVariant:
    name: str
    tier: str
    batch_weight: bool = False
    dd_threshold: Decimal | None = None
    sol_sub: bool = False

    def __post_init__(self) -> None:
        if self.tier not in TIERS:
            raise ResearchError(f"Unknown portfolio tier: {self.tier!r}")
        if self.dd_threshold is not None and not (ZERO < self.dd_threshold < _ONE):
            raise ResearchError(f"Invalid dd_threshold: {self.dd_threshold!r}")


V21_PORT_VARIANTS: tuple[SurvivalVariant, ...] = (
    # 1. Equal-risk controls
    SurvivalVariant("PORT_AGG_75", "PORT_AGG_75"),
    SurvivalVariant("PORT_MOD_175", "PORT_MOD_175"),
    # 2. Batch-Weight
    SurvivalVariant("PORT_AGG_75+BATCH", "PORT_AGG_75", batch_weight=True),
    SurvivalVariant("PORT_MOD_175+BATCH", "PORT_MOD_175", batch_weight=True),
    # 3. DD-Throttle (15% and 20% stability pair)
    SurvivalVariant("PORT_AGG_75+DD15", "PORT_AGG_75", dd_threshold=D("0.15")),
    SurvivalVariant("PORT_AGG_75+DD20", "PORT_AGG_75", dd_threshold=D("0.20")),
    SurvivalVariant("PORT_MOD_175+DD15", "PORT_MOD_175", dd_threshold=D("0.15")),
    SurvivalVariant("PORT_MOD_175+DD20", "PORT_MOD_175", dd_threshold=D("0.20")),
    # 4. Combined Batch-Weight + DD-Throttle
    SurvivalVariant(
        "PORT_AGG_75+BATCH+DD15", "PORT_AGG_75", batch_weight=True, dd_threshold=D("0.15")
    ),
    SurvivalVariant(
        "PORT_AGG_75+BATCH+DD20", "PORT_AGG_75", batch_weight=True, dd_threshold=D("0.20")
    ),
    SurvivalVariant(
        "PORT_MOD_175+BATCH+DD15", "PORT_MOD_175", batch_weight=True, dd_threshold=D("0.15")
    ),
    SurvivalVariant(
        "PORT_MOD_175+BATCH+DD20", "PORT_MOD_175", batch_weight=True, dd_threshold=D("0.20")
    ),
    # 5. Conditional SOL substitution controls
    SurvivalVariant("PORT_MOD_175+BATCH+SOL_SUB", "PORT_MOD_175", batch_weight=True, sol_sub=True),
    SurvivalVariant(
        "PORT_MOD_175+BATCH+DD15+SOL_SUB",
        "PORT_MOD_175",
        batch_weight=True,
        dd_threshold=D("0.15"),
        sol_sub=True,
    ),
)

VARIANT_BY_NAME: dict[str, SurvivalVariant] = {v.name: v for v in V21_PORT_VARIANTS}


def _period_of_ms(ts_ms: int) -> str:
    yr = datetime.fromtimestamp(ts_ms / 1000, UTC).year
    return "2026_stub" if yr == 2026 else str(yr)


def _compute_4h_marked_exposure(
    t: int,
    cash: Decimal,
    quantities: dict[str, Decimal],
    busy: dict[str, Trade],
    tapes: dict[str, Tape5m],
) -> tuple[Decimal, Exposure]:
    """Compute exact completed 4H-close marked NAV and Exposure strictly prior to orders at ``t``."""
    nav, gross_a, gross, signed, notional = cash, ZERO, ZERO, ZERO, ZERO
    for a, qty in sorted(quantities.items()):
        if qty:
            ticket = busy[a].ticket
            tape = tapes[a]
            mark = tape.mark_price(tape.bar_index_for_open(t) - 1, "close", allow_perp_proxy=True)
            assert mark is not None
            nav += qty * mark
            notional += abs(qty) * mark
            gross += abs(qty) * ticket.unit
            signed += qty * ticket.unit
            if ticket.request.sleeve == "A":
                gross_a += abs(qty) * ticket.unit
    if nav <= ZERO:
        raise ResearchError(f"Nonpositive portfolio NAV at {t}: {nav}")
    return nav, Exposure(gross_a / nav, gross / nav, signed / nav, notional / nav)


@exact
def simulate_v21(
    tapes: dict[str, Tape5m],
    signals: dict[str, list[L3Signal]],
    spec: PortfolioRiskSpec,
    *,
    adverse: bool = False,
    batch_weight: bool = False,
    dd_threshold: Decimal | None = None,
    pinned: PortfolioResult | None = None,
    sleeves: dict[str, str] | None = None,
    start_ms: int = OOS_START_MS,
) -> PortfolioResult:
    """Chronological 5m Decimal shared-margin replay with causal Batch-Weight & DD-Throttle."""
    if not tapes or set(signals) != set(tapes) or start_ms % MS_5M:
        raise ResearchError("Missing portfolio input or invalid start")
    if dd_threshold is not None and not (ZERO < dd_threshold < _ONE):
        raise ResearchError(f"Invalid dd_threshold: {dd_threshold!r}")
    ends = {t.last_close_ms for t in tapes.values()}
    if len(ends) != 1 or max(ends) >= DEV_CUTOFF_MS:
        raise ResearchError("Misaligned DEV tape endpoints")
    end_ms = ends.pop()
    bars = (end_ms - start_ms) // MS_5M

    schedule: dict[int, dict[str, L3Signal]] = defaultdict(dict)
    plans = {(d["ms"], d["asset"]): d for d in pinned.decisions} if pinned else {}
    paths = {}
    for a, tape in tapes.items():
        if tape.asset != a or tape.bar_index_for_open(start_ms) < 1:
            raise ResearchError("Asset or warmup mismatch")
        pair = make_short72_paths(a)
        paths[a] = pair[int(adverse)]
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

    # When DD-Throttle is enabled, step EVERY completed 4H clock from start_ms through the final
    # signal clock so HWM reflects completed 4H-close marked NAV even on non-signal clocks.
    if dd_threshold is not None and schedule:
        last_sig_ms = max(schedule)
        clocks: list[int] = list(range(start_ms, last_sig_ms + MS_4H, MS_4H))
    else:
        clocks = sorted(schedule)

    trades: list[Trade] = []
    decisions: list[dict[str, Any]] = []
    events: list[tuple[int, str, int, Decimal, Decimal]] = []
    busy: dict[str, Trade] = {}
    quantities: dict[str, Decimal] = defaultdict(lambda: ZERO)
    cash = INITIAL
    hwm = INITIAL
    dd_throttled = False

    for t in clocks:
        slot = (t - start_ms) // MS_5M * PHASES
        while events and events[0][0] < slot:
            _, a, _, dc, dq = heappop(events)
            cash += dc
            quantities[a] += dq
        busy = {a: tr for a, tr in busy.items() if tr.episode.free_decision_ms > t}

        batch = schedule.get(t)
        if batch is None:
            # Non-signal 4H close: update strictly causal 4H-close HWM & DD-Throttle latch.
            nav_4h, _ = _compute_4h_marked_exposure(t, cash, quantities, busy, tapes)
            if nav_4h >= hwm:
                hwm = nav_4h
                dd_throttled = False
            elif dd_threshold is not None and (hwm - nav_4h) / hwm >= dd_threshold:
                dd_throttled = True
            continue

        nav, held = _compute_4h_marked_exposure(t, cash, quantities, busy, tapes)
        if nav >= hwm:
            hwm = nav
            dd_throttled = False
        elif dd_threshold is not None and (hwm - nav) / hwm >= dd_threshold:
            dd_throttled = True

        dd_frac = (hwm - nav) / hwm
        raw_batch = len(batch)
        side_counts = Counter(s.side for s in batch.values())

        tickets, rows = {}, {}
        for a, sig in sorted(batch.items()):
            same_side_batch = side_counts[sig.side]
            batch_mult = _HALF if (batch_weight and same_side_batch == 1) else _ONE
            dd_mult = _HALF if (dd_threshold is not None and dd_throttled) else _ONE
            target = spec.per_trade_risk * batch_mult * dd_mult
            row: dict[str, Any] = {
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
                "target_exact": str(target),
                "half": batch_mult * dd_mult < _ONE,
                "batch": raw_batch,
                "raw_batch": raw_batch,
                "same_side_batch": same_side_batch,
                "batch_mult": float(batch_mult),
                "dd_mult": float(dd_mult),
                "dd_throttled": bool(dd_throttled),
                "hwm_4h": float(hwm),
                "dd_4h": float(dd_frac),
                "status": "BLOCKED",
                "reasons": [],
            }
            rows[a] = row
            decisions.append(row)
            if a in busy:
                row["reasons"] = ["SAME_SYMBOL"]
                continue
            ticket, reason = prepare(
                tapes[a], sig, paths[a], nav, target, (sleeves or {}).get(a, "A")
            )
            if ticket is None:
                row.update(reasons=["CAPACITY"], detail=reason)
                continue
            if pinned is not None:
                reference = plans[t, a]
                if reference["status"] == "BLOCKED":
                    row["reasons"] = reference["reasons"].copy()
                    continue
                ref_target = D(reference["target_exact"])
                ref_ceiling = D(reference["ceiling"])
                # Preserve BASE cap-clip ratio without leaking BASE's equity-curve throttle state.
                if dd_threshold is None:
                    pinned_target = ref_ceiling
                else:
                    cap_ratio = ref_ceiling / ref_target if ref_target > ZERO else _ONE
                    pinned_target = target * min(_ONE, cap_ratio)
                ticket = replace(
                    ticket,
                    request=replace(
                        ticket.request,
                        target=pinned_target,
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
            if pinned is not None and dd_threshold is None:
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
            cap = tape.bar_capacity(
                sig.bar_idx + 1, lot=path.terms.lot, capacity_fraction=path.config.capacity_fraction
            )
            if not cap:
                cap = tape.bar_capacity(
                    sig.bar_idx + 2,
                    lot=path.terms.lot,
                    capacity_fraction=path.config.capacity_fraction,
                )
            if cap * ticket.unit < FLOOR * D(row["target_exact"]) * nav:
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

    last = max((tr.episode.resolution_ms for tr in trades), default=start_ms)
    if last < OOS_72H_FULL_DAY_END_EXCL_MS:
        bars = min(bars, (OOS_72H_FULL_DAY_END_EXCL_MS - start_ms) // MS_5M)
    result = PortfolioResult(trades, decisions, cash, start_ms, bars)
    if pinned is not None and result.actions() != pinned.actions():
        raise ResearchError("Pinned calendar infeasible under adverse constraints")
    return result


def paired_v21(
    tapes: dict[str, Tape5m],
    signals: dict[str, list[L3Signal]],
    variant: SurvivalVariant,
) -> tuple[dict[str, PortfolioResult], dict[str, Any]]:
    """Run paired BASE_PROXY and ADVERSE_PROXY with zero entry/exit decision flips."""
    spec = TIERS[variant.tier]
    base = simulate_v21(
        tapes,
        signals,
        spec,
        adverse=False,
        batch_weight=variant.batch_weight,
        dd_threshold=variant.dd_threshold,
    )
    free = simulate_v21(
        tapes,
        signals,
        spec,
        adverse=True,
        batch_weight=variant.batch_weight,
        dd_threshold=variant.dd_threshold,
    )
    adv = simulate_v21(
        tapes,
        signals,
        spec,
        adverse=True,
        batch_weight=variant.batch_weight,
        dd_threshold=variant.dd_threshold,
        pinned=base,
    )
    pins = base.actions()
    if adv.actions() != pins or [_key(t.episode) for t in base.trades if t.episode.filled] != [
        _key(t.episode) for t in adv.trades if t.episode.filled
    ]:
        raise ResearchError(f"Paired entry/exit decision flip on {variant.name}")
    if variant.dd_threshold is None and any(
        x["status"] != y["status"] for x, y in zip(base.decisions, adv.decisions, strict=True)
    ):
        raise ResearchError(f"Paired clipping status flip on {variant.name}")

    unpinned_action_changes = [
        {"ms": t, "asset": a, "base": pins[t, a], "unpinned": v}
        for (t, a), v in free.actions().items()
        if pins[t, a] != v
    ]
    dd_state_diffs = sum(
        bool(x["dd_throttled"]) != bool(y["dd_throttled"])
        for x, y in zip(base.decisions, adv.decisions, strict=True)
    )
    return {BASE: base, ADV: adv}, {
        "pinned_decision_flips": 0,
        "unpinned_action_changes": unpinned_action_changes,
        "dd_throttle_state_diffs_base_vs_adv": dd_state_diffs,
        "pinned_size_differences_vs_free": sum(
            x.get("qty") != y.get("qty") for x, y in zip(adv.decisions, free.decisions, strict=True)
        ),
        "unpinned_final_nav": float(free.final_nav),
    }


def score_v21(
    result: PortfolioResult,
    tapes: dict[str, Tape5m],
    spec: PortfolioRiskSpec,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Compute full V2.0 scorecard plus V2.1 causal batch, DD-throttle, and turnover diagnostics."""
    stats, curves = score(result, tapes, spec)
    rows = result.decisions
    filled_rows = [d for d in rows if d["status"] != "BLOCKED"]

    norm_turnover = float(
        sum(tr.episode.turnover_usdt / tr.ticket.nav for tr in result.trades if tr.episode.filled)
    )
    be_bp = (
        float((stats["gross_usdt"] + stats["funding_usdt"]) / stats["turnover_usdt"] * 10000.0)
        if stats["turnover_usdt"] > 0
        else None
    )

    # Breakdown by period x same_side_batch and asset x same_side_batch (equal-weight trade R)
    by_period_batch: dict[str, dict[str, dict[str, Any]]] = {}
    for per in _PERIODS:
        by_period_batch[per] = {}
        per_rows = [r for r in filled_rows if _period_of_ms(r["ms"]) == per]
        for label, pred in (
            ("1", lambda r: r["same_side_batch"] == 1),
            ("2", lambda r: r["same_side_batch"] == 2),
            ("3", lambda r: r["same_side_batch"] == 3),
            (">=2", lambda r: r["same_side_batch"] >= 2),
        ):
            sub = [r for r in per_rows if pred(r)]
            rs = [r["net_pnl"] / r["committed"] for r in sub if r.get("committed", 0) > 0]
            by_period_batch[per][label] = {
                "trades": len(sub),
                "win_rate": float(sum(x > 0 for x in rs) / len(rs)) if rs else None,
                "mean_r": float(np.mean(rs)) if rs else None,
                "sum_r": float(np.sum(rs)) if rs else 0.0,
            }

    by_asset_batch: dict[str, dict[str, dict[str, Any]]] = {}
    for a in ASSETS:
        by_asset_batch[a] = {}
        a_rows = [r for r in filled_rows if r["asset"] == a]
        for label, pred in (
            ("1", lambda r: r["same_side_batch"] == 1),
            (">=2", lambda r: r["same_side_batch"] >= 2),
        ):
            sub = [r for r in a_rows if pred(r)]
            rs = [r["net_pnl"] / r["committed"] for r in sub if r.get("committed", 0) > 0]
            by_asset_batch[a][label] = {
                "trades": len(sub),
                "win_rate": float(sum(x > 0 for x in rs) / len(rs)) if rs else None,
                "mean_r": float(np.mean(rs)) if rs else None,
                "sum_r": float(np.sum(rs)) if rs else 0.0,
            }

    stats.update(
        norm_turnover=norm_turnover,
        be_cost_bp_side=be_bp,
        raw_batch_counts_all={
            str(k): int(v) for k, v in sorted(Counter(d["raw_batch"] for d in rows).items())
        },
        same_side_batch_counts_all={
            str(k): int(v) for k, v in sorted(Counter(d["same_side_batch"] for d in rows).items())
        },
        raw_batch_counts_filled={
            str(k): int(v) for k, v in sorted(Counter(d["raw_batch"] for d in filled_rows).items())
        },
        same_side_batch_counts_filled={
            str(k): int(v)
            for k, v in sorted(Counter(d["same_side_batch"] for d in filled_rows).items())
        },
        raw_vs_same_side_diffs=sum(d["raw_batch"] != d["same_side_batch"] for d in rows),
        same_side_vs_filled_batch_diffs=sum(
            d["same_side_batch"] != d.get("simultaneous", 0) for d in filled_rows
        ),
        dd_throttled_signals=sum(bool(d["dd_throttled"]) for d in rows),
        dd_throttled_fills=sum(bool(d["dd_throttled"]) for d in filled_rows),
        dd_throttled_fraction_fills=(
            float(sum(bool(d["dd_throttled"]) for d in filled_rows) / len(filled_rows))
            if filled_rows
            else 0.0
        ),
        batch_half_fills=sum(d["batch_mult"] < 1.0 for d in filled_rows),
        both_half_fills=sum(d["batch_mult"] < 1.0 and d["dd_mult"] < 1.0 for d in filled_rows),
        by_period_batch=by_period_batch,
        by_asset_batch=by_asset_batch,
    )
    return stats, curves


def sample_native_v21(
    variant_name: str, run: PortfolioResult, tapes: dict[str, Tape5m]
) -> list[dict[str, Any]]:
    """Stratified native Decimal lifecycle.py parity verification (zero decision flips)."""
    categories = {
        "PORT_AGG_75": ("simultaneous", "protection"),
        "PORT_AGG_75+BATCH": ("batch_half", "simultaneous"),
        "PORT_AGG_75+DD15": ("dd_throttled",),
        "PORT_AGG_75+BATCH+DD15": ("both_half", "dd_throttled"),
        "PORT_MOD_175+BATCH+DD15+SOL_SUB": ("both_half", "sol_protection"),
    }.get(variant_name, ())
    if not categories:
        return []
    rows = {(d["ms"], d["asset"]): d for d in run.decisions}
    strata: dict[str, list[Trade]] = {k: [] for k in categories}
    fills = [tr for tr in run.trades if tr.episode.filled]
    for tr in fills:
        ep = tr.episode
        d = rows[ep.decision_ms, ep.asset]
        tags = {
            "simultaneous": d.get("simultaneous", 0) > 1,
            "protection": ep.exit_label == "X3_PROT@72H" and ep.exit_reason.startswith("X3P_"),
            "batch_half": d["batch_mult"] < 1.0 and d["dd_mult"] == 1.0,
            "dd_throttled": d["dd_mult"] < 1.0,
            "both_half": d["batch_mult"] < 1.0 and d["dd_mult"] < 1.0,
            "sol_protection": ep.asset == "SOLUSDT"
            and ep.exit_label == "X3_PROT@72H"
            and ep.exit_reason.startswith("X3P_"),
        }
        for key in categories:
            if tags[key]:
                strata[key].append(tr)

    receipts = []
    for key, group in strata.items():
        if not group:
            raise ResearchError(f"Empty V21 native parity stratum {key} for {variant_name}")
        for idx in np.linspace(0, len(group) - 1, min(len(group), 8), dtype=int):
            tr = group[int(idx)]
            ep = tr.episode
            direct = tr.ticket.price(tapes[ep.asset], ep.planned_qty, direct=True)
            assert_short72_episode_parity(ep, direct, ctx=f"{variant_name} {key} {ep.decision_ms}")
            if ep.cash_qty_checkpoints != direct.cash_qty_checkpoints or _key(ep) != _key(direct):
                raise ResearchError(
                    f"V21 posting/decision discrepancy on {variant_name} {ep.decision_ms}"
                )
            receipts.append(
                {
                    "variant": variant_name,
                    "group": key,
                    "asset": ep.asset,
                    "ms": ep.decision_ms,
                    "exit": ep.exit_reason,
                    "policy": ep.exit_label,
                    "cost": ep.cost_name,
                    "nav": str(tr.ticket.nav),
                    "qty": str(ep.planned_qty),
                    "net": str(ep.net_usdt),
                    "resolution_ms": ep.resolution_ms,
                    "decision_flips": 0,
                }
            )
    return receipts


def variant_signals_v21(
    variant: SurvivalVariant, baseline: dict[str, list[L3Signal]]
) -> dict[str, list[L3Signal]]:
    signals = dict(baseline)
    if variant.sol_sub:
        signals["SOLUSDT"] = [replace(s, exit_spec=X3_PROT_72H_EXT) for s in baseline["SOLUSDT"]]
    return signals


def study_v21_variant(
    variant_name: str,
    tapes: dict[str, Tape5m],
    baseline: dict[str, list[L3Signal]],
    excluded_sol_ms: set[int],
) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Run paired study, gap-free SOL check, and stratified native Decimal parity for one variant."""
    variant = VARIANT_BY_NAME[variant_name]
    spec = TIERS[variant.tier]
    signals = variant_signals_v21(variant, baseline)
    runs, pair = paired_v21(tapes, signals, variant)

    kept = [s for s in signals["SOLUSDT"] if s.decision_ms not in excluded_sol_ms]
    dropped = len(signals["SOLUSDT"]) - len(kept)
    clean = paired_v21(tapes, dict(signals, SOLUSDT=kept), variant)[0] if dropped else runs

    metrics: dict[str, Any] = {}
    curves: dict[str, list[dict[str, Any]]] = {}
    logs: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    for cost, run in runs.items():
        stats, curves[cost] = score_v21(run, tapes, spec)
        checks.extend(sample_native_v21(variant_name, run, tapes))
        logs.extend(dict(variant=variant_name, cost=cost, **d) for d in run.decisions)
        safe = score_v21(clean[cost], tapes, spec)[0] if dropped else stats
        if safe["exposed_trades"]:
            raise ResearchError(f"Residual SOL mark gap on {variant_name} {cost}")
        stats["gap_free"] = {
            "suppressed": dropped,
            "net_return": safe["net_return"],
            "max_dd": safe["max_dd"],
            "trades": safe["trades"],
            "exposed_trades": safe["exposed_trades"],
            "delta_return": safe["net_return"] - stats["net_return"],
        }
        metrics[cost] = stats
    return {"l3": metrics, "pair": pair, "native": checks}, curves, logs


def evaluate_batch_weight_gate(
    parent_l3: dict[str, Any], child_l3: dict[str, Any]
) -> dict[str, Any]:
    """Ratified hard kill gate for Batch-Weight."""
    p_adv, c_adv = parent_l3[ADV], child_l3[ADV]
    period_deltas_return: dict[str, float] = {}
    period_deltas_rdd: dict[str, float | None] = {}
    periods_improved_return = 0
    periods_improved_rdd = 0
    for per in _PERIODS:
        pr = p_adv["annual"][per]["net_return"]
        cr = c_adv["annual"][per]["net_return"]
        pdd = p_adv["annual"][per]["max_dd"]
        cdd = c_adv["annual"][per]["max_dd"]
        period_deltas_return[per] = float(cr - pr)
        if cr > pr:
            periods_improved_return += 1
        p_rdd = pr / pdd if pdd > 0 else None
        c_rdd = cr / cdd if cdd > 0 else None
        if p_rdd is not None and c_rdd is not None:
            period_deltas_rdd[per] = float(c_rdd - p_rdd)
            if c_rdd > p_rdd:
                periods_improved_rdd += 1
        else:
            period_deltas_rdd[per] = None

    p_ratio, c_ratio = p_adv["return_over_dd"], c_adv["return_over_dd"]
    adv_rdd_lift = (
        float(c_ratio / p_ratio - 1.0)
        if p_ratio is not None and p_ratio > 0 and c_ratio is not None
        else None
    )
    usdt_turnover_cut = (
        float(1.0 - c_adv["turnover_usdt"] / p_adv["turnover_usdt"])
        if p_adv["turnover_usdt"] > 0
        else None
    )
    norm_turnover_cut = (
        float(1.0 - c_adv["norm_turnover"] / p_adv["norm_turnover"])
        if p_adv["norm_turnover"] > 0
        else None
    )
    # Audit 2026_stub same_side_batch==3 performance explicitly
    stub_b3_audit = c_adv["by_period_batch"]["2026_stub"]["3"]
    stub_b1_audit = c_adv["by_period_batch"]["2026_stub"]["1"]

    periods_b2_gt_b1 = 0
    for per in _PERIODS:
        m1 = p_adv["by_period_batch"][per]["1"]["mean_r"]
        m2 = p_adv["by_period_batch"][per][">=2"]["mean_r"]
        if m1 is not None and m2 is not None and m2 > m1:
            periods_b2_gt_b1 += 1
    assets_b2_gt_b1 = 0
    for a in ASSETS:
        m1 = p_adv["by_asset_batch"][a]["1"]["mean_r"]
        m2 = p_adv["by_asset_batch"][a][">=2"]["mean_r"]
        if m1 is not None and m2 is not None and m2 > m1:
            assets_b2_gt_b1 += 1

    gate_periods_rdd = periods_improved_rdd >= 3
    gate_b2_gt_b1 = periods_b2_gt_b1 >= 3 and assets_b2_gt_b1 >= 2
    gate_rdd = adv_rdd_lift is not None and adv_rdd_lift >= 0.15 - 1e-12
    # Report both raw L3 USDT turnover cut and NAV-normalized turnover cut transparently.
    gate_turnover_norm = norm_turnover_cut is not None and norm_turnover_cut >= 0.20 - 1e-12
    gate_turnover_usdt = usdt_turnover_cut is not None and usdt_turnover_cut >= 0.20 - 1e-12
    passed = gate_periods_rdd and gate_b2_gt_b1 and gate_rdd and gate_turnover_norm
    return {
        "periods_improved_return": periods_improved_return,
        "periods_improved_rdd": periods_improved_rdd,
        "periods_b2_gt_b1": periods_b2_gt_b1,
        "assets_b2_gt_b1": assets_b2_gt_b1,
        "period_deltas_return": period_deltas_return,
        "period_deltas_rdd": period_deltas_rdd,
        "adv_rdd_lift": adv_rdd_lift,
        "norm_turnover_reduction": norm_turnover_cut,
        "usdt_turnover_reduction": usdt_turnover_cut,
        "stub_2026_batch3_audit": stub_b3_audit,
        "stub_2026_batch1_audit": stub_b1_audit,
        "gates": {
            "periods_rdd_ge_3_of_4": gate_periods_rdd,
            "periods_return_ge_3_of_4": periods_improved_return >= 3,
            "periods_b2_gt_b1_ge_3_of_4": periods_b2_gt_b1 >= 3,
            "assets_b2_gt_b1_ge_2_of_3": assets_b2_gt_b1 >= 2,
            "adv_rdd_lift_ge_15pct": gate_rdd,
            "norm_turnover_cut_ge_20pct": gate_turnover_norm,
            "usdt_turnover_cut_ge_20pct": gate_turnover_usdt,
        },
        "verdict": "KEEP_BATCH_WEIGHT" if passed else "KILL_BATCH_WEIGHT",
    }


def _compound_23_25(annual: dict[str, dict[str, float]]) -> float:
    return float(np.prod([1.0 + annual[y]["net_return"] for y in ("2023", "2024", "2025")]) - 1.0)


def evaluate_dd_throttle_gate(
    parent_l3: dict[str, Any],
    dd15_l3: dict[str, Any],
    dd20_l3: dict[str, Any],
) -> dict[str, Any]:
    """Ratified hard kill gate for DD-Throttle across BOTH 15% and 20% thresholds."""
    p_adv = parent_l3[ADV]
    p_comp = _compound_23_25(p_adv["annual"])
    p_dd = p_adv["max_dd"]
    p_stub_dd = p_adv["annual"]["2026_stub"]["max_dd"]
    p_rdd = p_adv["return_over_dd"]

    by_thresh: dict[str, dict[str, Any]] = {}
    for label, child_l3 in (("DD15", dd15_l3), ("DD20", dd20_l3)):
        c_adv = child_l3[ADV]
        dd_cut = float(1.0 - c_adv["max_dd"] / p_dd) if p_dd > 0 else None
        stub_dd_cut = (
            float(1.0 - c_adv["annual"]["2026_stub"]["max_dd"] / p_stub_dd)
            if p_stub_dd > 0
            else None
        )
        c_comp = _compound_23_25(c_adv["annual"])
        ret_retention = float(c_comp / p_comp) if p_comp > 0 else None
        rdd_lift = (
            float(c_adv["return_over_dd"] / p_rdd - 1.0)
            if p_rdd is not None and p_rdd > 0 and c_adv["return_over_dd"] is not None
            else None
        )
        gates = {
            "adv_max_dd_cut_ge_15pct": dd_cut is not None and dd_cut >= 0.15 - 1e-12,
            "stub_2026_dd_cut_ge_25pct": stub_dd_cut is not None and stub_dd_cut >= 0.25 - 1e-12,
            "ret_23_25_retention_ge_85pct": ret_retention is not None
            and ret_retention >= 0.85 - 1e-12,
            "adv_rdd_lift_ge_15pct": rdd_lift is not None and rdd_lift >= 0.15 - 1e-12,
        }
        by_thresh[label] = {
            "adv_max_dd_cut": dd_cut,
            "stub_2026_dd_cut": stub_dd_cut,
            "ret_23_25_parent": p_comp,
            "ret_23_25_child": c_comp,
            "ret_23_25_retention": ret_retention,
            "adv_rdd_lift": rdd_lift,
            "gates": gates,
            "passed": all(gates.values()),
        }
    both_passed = all(v["passed"] for v in by_thresh.values())
    return {
        "thresholds": by_thresh,
        "verdict": "KEEP_DD_THROTTLE" if both_passed else "KILL_DD_THROTTLE",
    }


__all__ = [
    "V21_PORT_VARIANTS",
    "VARIANT_BY_NAME",
    "SurvivalVariant",
    "evaluate_batch_weight_gate",
    "evaluate_dd_throttle_gate",
    "paired_v21",
    "sample_native_v21",
    "score_v21",
    "simulate_v21",
    "study_v21_variant",
    "variant_signals_v21",
]
