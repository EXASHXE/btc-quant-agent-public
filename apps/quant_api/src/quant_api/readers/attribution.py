"""Read-only attribution decomposition across baseline, shadow V2, execution_lift, manual journal, AI advice, and exchange history."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

from quant_core.exchange_history import APP_ID as EXCHANGE_HISTORY_APP_ID
from quant_core.portfolio_rebalancer import REBALANCER_CHECKPOINT_KIND
from quant_core.shadow_v2 import (
    PORTFOLIO_SHADOW_SUPPRESSED_TABLE,
    PORTFOLIO_SHADOW_TIERS_TABLE,
    SHADOW_OBSERVATIONS_TABLE,
    compute_shadow_payload_sha256,
    compute_tier_snapshot_payload_sha256,
)
from quant_transport.sqlite_util import open_readonly_sqlite, sqlite_table_exists

from ..agent.fencing import sanitize_text
from ..agent.memory import StructuredMemory
from ..execution_store import ExecutionReader
from ..schemas import amount, envelope
from ..terminal_store import TerminalStore
from . import READ_ERRORS, source

MANUAL_JOURNAL_APP_ID = 0x514D544A
_ZERO = Decimal("0")
_BPS = Decimal("10000")
_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
_DEFAULT_REFERENCE_TIERS: tuple[str, ...] = ("5000", "2000", "1000")


def _utc_date_from_day(utc_day: int) -> str:
    return (_EPOCH_UTC + timedelta(days=utc_day)).strftime("%Y-%m-%d")


def _bps_of(numerator: Decimal, denom: Decimal) -> Decimal:
    if denom <= _ZERO:
        return _ZERO
    with localcontext() as ctx:
        ctx.prec = 40
        return (numerator / denom) * _BPS


def _read_shadow_v4_daily(
    config,
    *,
    now_ms: int,
    symbol: str | None = None,
    strategy_id: str | None = None,
) -> tuple[str, dict[tuple[str, str, str, int], dict[str, Any]], dict[str, dict[str, Any]]]:
    """Read multi-tier Shadow V4 snapshots & suppressed counts aggregated by (strategy, spec, tier, day)."""
    by_key: dict[tuple[str, str, str, int], dict[str, Any]] = {}
    tier_latest: dict[tuple[str, str, str], dict[str, Any]] = {}
    try:
        with source(config, "prospective_scorecard") as db:
            if not sqlite_table_exists(db, PORTFOLIO_SHADOW_TIERS_TABLE):
                return "UNAVAILABLE", {}, {}
            rows = db.execute(
                f"""SELECT * FROM {PORTFOLIO_SHADOW_TIERS_TABLE}
                    WHERE cycle_ms<=?
                      AND (? IS NULL OR strategy_id=?)
                    ORDER BY cycle_ms ASC, tier_usdt ASC""",
                (now_ms, strategy_id, strategy_id),
            ).fetchall()
            if not rows:
                return "UNAVAILABLE", {}, {}

            sup_notional_by_day: dict[tuple[str, str, str, int, str], Decimal] = defaultdict(Decimal)
            if sqlite_table_exists(db, PORTFOLIO_SHADOW_SUPPRESSED_TABLE):
                srows = db.execute(
                    f"""SELECT strategy_id, spec_sha256, tier_usdt, utc_day, symbol, raw_notional_usdt
                        FROM {PORTFOLIO_SHADOW_SUPPRESSED_TABLE}
                        WHERE cycle_ms<=?
                          AND (? IS NULL OR strategy_id=?)
                          AND (? IS NULL OR symbol=?)""",
                    (now_ms, strategy_id, strategy_id, symbol, symbol),
                ).fetchall()
                for sr in srows:
                    skey = (
                        sr["strategy_id"],
                        sr["spec_sha256"],
                        sr["tier_usdt"],
                        int(sr["utc_day"]),
                        sr["symbol"],
                    )
                    sup_notional_by_day[skey] += Decimal(sr["raw_notional_usdt"])

            for row in rows:
                data = dict(row)
                if compute_tier_snapshot_payload_sha256(data) != data["payload_sha256"]:
                    raise ValueError("SHADOW_TIER_SNAPSHOT_DIGEST")
                sid = data["strategy_id"]
                spec = data["spec_sha256"]
                tier = data["tier_usdt"]
                day = int(data["utc_day"])
                key = (sid, spec, tier, day)
                eq_before = Decimal(data["equity_before_usdt"])
                eq_after = Decimal(data["equity_after_usdt"])
                fees = Decimal(data["fees_usdt"])
                slip = Decimal(data["slippage_usdt"])
                fund = Decimal(data["funding_usdt"])
                turn = Decimal(data["turnover_usdt"])
                sup_map = json.loads(data["suppressed_by_symbol_json"])
                if symbol is not None:
                    sup_map = {k: v for k, v in sup_map.items() if k == symbol}

                bucket = by_key.get(key)
                if bucket is None:
                    bucket = {
                        "strategy_id": sid,
                        "strategy_version": data["strategy_version"],
                        "spec_sha256": spec,
                        "tier_usdt": tier,
                        "utc_day": day,
                        "start_equity_usdt": eq_before,
                        "end_equity_usdt": eq_after,
                        "fees_usdt": _ZERO,
                        "slippage_usdt": _ZERO,
                        "funding_usdt": _ZERO,
                        "turnover_usdt": _ZERO,
                        "orders_executed": 0,
                        "restart_count": 0,
                        "cycles": {},
                        "suppressed_by_symbol": defaultdict(int),
                        "suppressed_notional_by_symbol_usdt": defaultdict(Decimal),
                    }
                    by_key[key] = bucket

                bucket["end_equity_usdt"] = eq_after
                bucket["fees_usdt"] += fees
                bucket["slippage_usdt"] += slip
                bucket["funding_usdt"] += fund
                bucket["turnover_usdt"] += turn
                bucket["orders_executed"] += int(data["orders_executed_count"])
                bucket["cycles"][str(int(data["bar_cutoff_ms"]))] = data["decision_sha256"]
                for sym_k, cnt in sup_map.items():
                    bucket["suppressed_by_symbol"][sym_k] += int(cnt)

                tier_latest[(sid, spec, tier)] = {
                    "strategy_id": sid,
                    "spec_sha256": spec,
                    "tier_usdt": tier,
                    "initial_equity_usdt": data["initial_equity_usdt"],
                    "latest_equity_usdt": data["equity_after_usdt"],
                    "cumulative_return_bps": amount(
                        _bps_of(
                            Decimal(data["equity_after_usdt"]) - Decimal(data["initial_equity_usdt"]),
                            Decimal(data["initial_equity_usdt"]),
                        )
                    ),
                    "cumulative_fees_usdt": data["cumulative_fees_usdt"],
                    "cumulative_slippage_usdt": data["cumulative_slippage_usdt"],
                    "cumulative_funding_usdt": data["cumulative_funding_usdt"],
                    "latest_cycle_ms": int(data["cycle_ms"]),
                    "positions": json.loads(data["positions_json"]),
                    "realized_weights": json.loads(data["realized_weights_json"]),
                }

            for (sid, spec, tier, day, sym_k), not_u in sup_notional_by_day.items():
                bucket = by_key.get((sid, spec, tier, day))
                if bucket is not None:
                    bucket["suppressed_notional_by_symbol_usdt"][sym_k] = not_u

            # Attach cumulative suppressed counts to tier summary.
            tier_summary: dict[str, dict[str, Any]] = {}
            for (sid, spec, tier), info in sorted(tier_latest.items()):
                sup_totals: dict[str, int] = defaultdict(int)
                for (b_sid, b_spec, b_tier, _day), b in by_key.items():
                    if b_sid == sid and b_spec == spec and b_tier == tier:
                        for sk, sv in b["suppressed_by_symbol"].items():
                            sup_totals[sk] += sv
                info["unfillable_suppressed_total"] = sum(sup_totals.values())
                info["unfillable_suppressed_by_symbol"] = dict(sorted(sup_totals.items()))
                tier_summary[tier] = info

        return "AVAILABLE", by_key, tier_summary
    except READ_ERRORS:
        return "UNAVAILABLE", {}, {}


def _read_live_v4_daily(
    config,
    *,
    symbol: str | None = None,
    strategy_id: str | None = None,
) -> tuple[str, str | None, dict[tuple[str, str, int], dict[str, Any]]]:
    """Read Live/Simulation PortfolioRebalancer daily stats from trade_execution.sqlite."""
    try:
        saved = ExecutionReader(config.execution_db).pilot_checkpoint()
    except READ_ERRORS:
        return "UNAVAILABLE", None, {}
    if not isinstance(saved, dict) or saved.get("kind") != REBALANCER_CHECKPOINT_KIND:
        return "UNAVAILABLE", None, {}
    sid = saved["strategy_id"]
    spec = saved["spec_sha256"]
    if strategy_id is not None and sid != strategy_id:
        return "UNAVAILABLE", None, {}
    live_tier = str(saved.get("initial_cash_usdt") or "500")
    raw_days = saved.get("daily_stats") or {}
    out: dict[tuple[str, str, int], dict[str, Any]] = {}
    for day_str, stats in raw_days.items():
        day = int(day_str)
        sup_map = dict(stats.get("suppressed_by_symbol") or {})
        sup_not = {
            k: Decimal(str(v))
            for k, v in (stats.get("suppressed_notional_by_symbol_usdt") or {}).items()
        }
        if symbol is not None:
            sup_map = {k: v for k, v in sup_map.items() if k == symbol}
            sup_not = {k: v for k, v in sup_not.items() if k == symbol}
        out[(sid, spec, day)] = {
            "strategy_id": sid,
            "strategy_version": saved.get("strategy_version", "1.0.0"),
            "spec_sha256": spec,
            "tier_usdt": live_tier,
            "utc_day": day,
            "start_equity_usdt": Decimal(str(stats["start_equity_usdt"])),
            "end_equity_usdt": Decimal(str(stats["end_equity_usdt"])),
            "fees_usdt": Decimal(str(stats.get("fees_usdt", "0"))),
            "slippage_usdt": Decimal(str(stats.get("slippage_usdt", "0"))),
            "funding_usdt": Decimal(str(stats.get("funding_usdt", "0"))),
            "turnover_usdt": Decimal(str(stats.get("turnover_usdt", "0"))),
            "orders_executed": int(stats.get("orders_executed", 0)),
            "restart_count": int(stats.get("restart_count", 0)),
            "cycles": {str(k): str(v) for k, v in (stats.get("cycles") or {}).items()},
            "suppressed_by_symbol": sup_map,
            "suppressed_notional_by_symbol_usdt": sup_not,
        }
    return ("AVAILABLE" if out else "UNAVAILABLE"), live_tier, out


def _decompose_four_way_day(
    live: dict[str, Any],
    ref: dict[str, Any],
    *,
    shadow_same_tier: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Exact additive attribution: Live ($500) or Shadow Proxy vs Shadow ($5,000 / $2,000 / $1,000).

    Identity:
      signal_parity.return_diff_bps
      + min_notional_lot_gap.return_diff_bps
      + slippage_and_fee_diff.return_diff_bps
      + funding_and_restart_diff.return_diff_bps
      + unattributed_bps
      == live_return_bps - shadow_return_bps

    Coverage:
      Numeric ``parity_pct`` / ``signal_parity_pct`` requires ``overlap_decisions > 0``.
      When ``overlap_decisions == 0``, parity fields are ``None`` and ``parity_status="NO_OVERLAP"``.

    Honest residual:
      Unexplained gross return differences are NEVER attributed to ``restart_diff_bps``
      when ``restart_count == 0`` or evidence is missing; they are recorded in ``unattributed_bps``.
    """
    with localcontext() as ctx:
        ctx.prec = 40
        l_start = live["start_equity_usdt"]
        l_end = live["end_equity_usdt"]
        r_start = ref["start_equity_usdt"]
        r_end = ref["end_equity_usdt"]

        live_ret_bps = _bps_of(l_end - l_start, l_start)
        ref_ret_bps = _bps_of(r_end - r_start, r_start)
        total_diff_bps = live_ret_bps - ref_ret_bps

        # (3) Slippage and fee drag (negative drag = cost reduces return).
        live_fee_drag_bps = -_bps_of(live["fees_usdt"], l_start)
        ref_fee_drag_bps = -_bps_of(ref["fees_usdt"], r_start)
        fee_diff_bps = live_fee_drag_bps - ref_fee_drag_bps

        live_slip_drag_bps = -_bps_of(live["slippage_usdt"], l_start)
        ref_slip_drag_bps = -_bps_of(ref["slippage_usdt"], r_start)
        slip_diff_bps = live_slip_drag_bps - ref_slip_drag_bps
        slip_and_fee_bps = fee_diff_bps + slip_diff_bps

        # (4a) Funding return component.
        live_fund_bps = _bps_of(live["funding_usdt"], l_start)
        ref_fund_bps = _bps_of(ref["funding_usdt"], r_start)
        fund_diff_bps = live_fund_bps - ref_fund_bps

        # Pure gross price returns before fees, slippage, and funding.
        live_gross_bps = live_ret_bps - live_fee_drag_bps - live_slip_drag_bps - live_fund_bps
        ref_gross_bps = ref_ret_bps - ref_fee_drag_bps - ref_slip_drag_bps - ref_fund_bps
        gross_diff_bps = live_gross_bps - ref_gross_bps

        # (1) Signal parity across shared bar cutoffs.
        l_cycles = live["cycles"]
        r_cycles = ref["cycles"]
        l_keys = set(l_cycles)
        r_keys = set(r_cycles)
        shared_ts = sorted(l_keys & r_keys)
        overlap_decisions = len(shared_ts)
        total_decisions = len(l_keys | r_keys)
        matched = sum(1 for ts in shared_ts if l_cycles[ts] == r_cycles[ts])
        mismatched = overlap_decisions - matched
        live_only = len(l_keys - r_keys)
        shadow_only = len(r_keys - l_keys)
        if overlap_decisions == 0:
            parity_ratio: Decimal | None = None
            parity_pct: Decimal | None = None
            parity_status = "NO_OVERLAP"
        else:
            parity_ratio = Decimal(matched) / Decimal(overlap_decisions)
            parity_pct = parity_ratio * Decimal("100")
            parity_status = "OK" if (live_only == 0 and shadow_only == 0) else "PARTIAL_OVERLAP"
        restart_count = int(live.get("restart_count", 0))

        # (2) Min-notional / lot-floor gap vs signal parity vs restart drift vs unattributed residual.
        # NEVER fabricate restart_diff_bps when restart_count == 0 or evidence is missing.
        restart_diff_bps = _ZERO
        unattributed_bps = _ZERO
        if shadow_same_tier is not None and shadow_same_tier["start_equity_usdt"] > _ZERO:
            s_start = shadow_same_tier["start_equity_usdt"]
            s_end = shadow_same_tier["end_equity_usdt"]
            s_ret = _bps_of(s_end - s_start, s_start)
            s_fee = -_bps_of(shadow_same_tier["fees_usdt"], s_start)
            s_slip = -_bps_of(shadow_same_tier["slippage_usdt"], s_start)
            s_fund = _bps_of(shadow_same_tier["funding_usdt"], s_start)
            s_gross = s_ret - s_fee - s_slip - s_fund
            # Pure capital-tier structural gap isolated by comparing same-signal Shadow $500 vs Shadow $T.
            lot_gap_bps = s_gross - ref_gross_bps
            rem_gross = gross_diff_bps - lot_gap_bps
            if mismatched > 0:
                sig_diff_bps = rem_gross
            elif restart_count > 0 and rem_gross != _ZERO:
                sig_diff_bps = _ZERO
                restart_diff_bps = rem_gross
            else:
                sig_diff_bps = _ZERO
                unattributed_bps = rem_gross
        else:
            if mismatched > 0:
                sig_diff_bps = gross_diff_bps
                lot_gap_bps = _ZERO
            elif restart_count > 0 and (live_only > 0 or shadow_only > 0):
                sig_diff_bps = _ZERO
                lot_gap_bps = _ZERO
                restart_diff_bps = gross_diff_bps
            elif overlap_decisions == 0:
                sig_diff_bps = _ZERO
                lot_gap_bps = _ZERO
                unattributed_bps = gross_diff_bps
            else:
                sig_diff_bps = _ZERO
                lot_gap_bps = gross_diff_bps

        funding_and_restart_bps = fund_diff_bps + restart_diff_bps
        reconstructed = (
            sig_diff_bps
            + lot_gap_bps
            + slip_and_fee_bps
            + funding_and_restart_bps
            + unattributed_bps
        )
        residual = total_diff_bps - reconstructed

        # Live-account USDT equivalents of each component (exact conservation):
        # delta_usdt = (delta_bps / 10000) * live_start_equity
        total_diff_usdt = (total_diff_bps / _BPS) * l_start
        sig_diff_usdt = (sig_diff_bps / _BPS) * l_start
        lot_gap_usdt = (lot_gap_bps / _BPS) * l_start
        slip_and_fee_usdt = (slip_and_fee_bps / _BPS) * l_start
        funding_and_restart_usdt = (funding_and_restart_bps / _BPS) * l_start
        unattributed_usdt = (unattributed_bps / _BPS) * l_start

    live_sup = {k: int(v) for k, v in sorted(live["suppressed_by_symbol"].items()) if int(v) > 0}
    ref_sup = {k: int(v) for k, v in sorted(ref["suppressed_by_symbol"].items()) if int(v) > 0}
    sup_notional = {
        k: amount(v)
        for k, v in sorted(live["suppressed_notional_by_symbol_usdt"].items())
        if v > _ZERO
    }
    return {
        "live_tier_usdt": live["tier_usdt"],
        "reference_tier_usdt": ref["tier_usdt"],
        "live_start_equity_usdt": amount(l_start),
        "live_equity_usdt": amount(l_end),
        "shadow_start_equity_usdt": amount(r_start),
        "shadow_equity_usdt": amount(r_end),
        "live_return_bps": amount(live_ret_bps),
        "shadow_return_bps": amount(ref_ret_bps),
        "total_return_diff_bps": amount(total_diff_bps),
        "total_return_diff_usdt": amount(total_diff_usdt),
        "signal_parity": {
            "matched_cycles": matched,
            "mismatched_cycles": mismatched,
            "live_only_cycles": live_only,
            "shadow_only_cycles": shadow_only,
            "overlap_decisions": overlap_decisions,
            "total_decisions": total_decisions,
            "parity_status": parity_status,
            "parity_ratio": amount(parity_ratio),
            "parity_pct": amount(parity_pct),
            "signal_parity_pct": amount(parity_pct),
            "return_diff_bps": amount(sig_diff_bps),
            "return_diff_usdt": amount(sig_diff_usdt),
        },
        "min_notional_lot_gap": {
            "return_diff_bps": amount(lot_gap_bps),
            "return_diff_usdt": amount(lot_gap_usdt),
            "live_unfillable_suppressed_total": sum(live_sup.values()),
            "shadow_unfillable_suppressed_total": sum(ref_sup.values()),
            "unfillable_suppressed_by_symbol": live_sup,
            "shadow_unfillable_suppressed_by_symbol": ref_sup,
            "suppressed_notional_usdt_by_symbol": sup_notional,
        },
        "slippage_and_fee_diff": {
            "return_diff_bps": amount(slip_and_fee_bps),
            "return_diff_usdt": amount(slip_and_fee_usdt),
            "fee_diff_bps": amount(fee_diff_bps),
            "slippage_diff_bps": amount(slip_diff_bps),
            "live_fee_drag_bps": amount(live_fee_drag_bps),
            "shadow_fee_drag_bps": amount(ref_fee_drag_bps),
            "live_slippage_drag_bps": amount(live_slip_drag_bps),
            "shadow_slippage_drag_bps": amount(ref_slip_drag_bps),
        },
        "funding_and_restart_diff": {
            "return_diff_bps": amount(funding_and_restart_bps),
            "return_diff_usdt": amount(funding_and_restart_usdt),
            "funding_diff_bps": amount(fund_diff_bps),
            "restart_diff_bps": amount(restart_diff_bps),
            "live_funding_bps": amount(live_fund_bps),
            "shadow_funding_bps": amount(ref_fund_bps),
            "live_restart_count": restart_count,
        },
        "funding_bps": amount(fund_diff_bps),
        "restart_bps": amount(restart_diff_bps),
        "unattributed_bps": amount(unattributed_bps),
        "unattributed_usdt": amount(unattributed_usdt),
        "unattributed_diff": {
            "return_diff_bps": amount(unattributed_bps),
            "return_diff_usdt": amount(unattributed_usdt),
        },
        "conservation_residual_bps": amount(residual),
        "conservation_passed": residual == _ZERO,
    }


def _compute_daily_four_way_attribution(
    config,
    now_ms: int,
    *,
    symbol: str | None = None,
    strategy_id: str | None = None,
    reference_tier: str | None = None,
) -> dict[str, Any]:
    """Compute daily 4-way attribution comparing Live ($500) vs Shadow ($5,000/$2,000/$1,000)."""
    sh_status, shadow_days, tier_summary = _read_shadow_v4_daily(
        config, now_ms=now_ms, symbol=symbol, strategy_id=strategy_id
    )
    lv_status, live_tier_usdt, live_days = _read_live_v4_daily(
        config, symbol=symbol, strategy_id=strategy_id
    )

    if sh_status != "AVAILABLE" and lv_status != "AVAILABLE":
        return {
            "status": "UNAVAILABLE",
            "live_source": None,
            "comparison_source": None,
            "live_tier_usdt": None,
            "primary_reference_tier_usdt": reference_tier or "5000",
            "reference_tiers_usdt": [],
            "shadow_tiers_summary": {},
            "days": [],
            "totals": None,
        }

    # If live execution worker has no V4 checkpoint yet, use Shadow $500 tier as proxy live lane
    # so small-account attribution ($500 vs $5,000/$2,000/$1,000) stays observable in shadow-only mode.
    live_source = "EXECUTION_WORKER"
    comparison_source = "LIVE_EXECUTION"
    if not live_days and sh_status == "AVAILABLE":
        live_source = "SHADOW_500_PROXY"
        comparison_source = "SHADOW_500_PROXY"
        live_tier_usdt = "500"
        for (sid, spec, tier, day), bucket in shadow_days.items():
            if tier == "500":
                live_days[(sid, spec, day)] = bucket

    available_tiers = sorted(
        {tier for (_sid, _spec, tier, _day) in shadow_days},
        key=lambda t: Decimal(t),
        reverse=True,
    )
    ref_tiers = [t for t in _DEFAULT_REFERENCE_TIERS if t in available_tiers]
    for t in available_tiers:
        if t != (live_tier_usdt or "500") and t not in ref_tiers:
            ref_tiers.append(t)

    primary_ref = reference_tier if reference_tier in available_tiers else (
        "5000" if "5000" in available_tiers else (ref_tiers[0] if ref_tiers else "5000")
    )

    day_rows: list[dict[str, Any]] = []
    tot_live_ret = _ZERO
    tot_ref_ret = _ZERO
    tot_sig = _ZERO
    tot_lot = _ZERO
    tot_slip_fee = _ZERO
    tot_fund_rst = _ZERO
    tot_fund = _ZERO
    tot_restart = _ZERO
    tot_unattributed = _ZERO
    tot_overlap = 0
    tot_decisions = 0
    tot_sup_by_sym: dict[str, int] = defaultdict(int)

    for (sid, spec, day), live_b in sorted(live_days.items(), key=lambda kv: kv[0][2], reverse=True):
        comparisons: dict[str, dict[str, Any]] = {}
        shadow_same = shadow_days.get((sid, spec, live_b["tier_usdt"], day))
        for rt in ref_tiers:
            ref_b = shadow_days.get((sid, spec, rt, day))
            if ref_b is not None:
                comparisons[rt] = _decompose_four_way_day(
                    live_b, ref_b, shadow_same_tier=shadow_same
                )
        primary_comp = comparisons.get(primary_ref) or (
            next(iter(comparisons.values())) if comparisons else None
        )
        if primary_comp is None:
            continue
        tot_live_ret += Decimal(primary_comp["live_return_bps"])
        tot_ref_ret += Decimal(primary_comp["shadow_return_bps"])
        tot_sig += Decimal(primary_comp["signal_parity"]["return_diff_bps"])
        tot_lot += Decimal(primary_comp["min_notional_lot_gap"]["return_diff_bps"])
        tot_slip_fee += Decimal(primary_comp["slippage_and_fee_diff"]["return_diff_bps"])
        tot_fund_rst += Decimal(primary_comp["funding_and_restart_diff"]["return_diff_bps"])
        tot_fund += Decimal(primary_comp["funding_bps"])
        tot_restart += Decimal(primary_comp["restart_bps"])
        tot_unattributed += Decimal(primary_comp["unattributed_bps"])
        tot_overlap += int(primary_comp["signal_parity"]["overlap_decisions"])
        tot_decisions += int(primary_comp["signal_parity"]["total_decisions"])
        for sk, sv in primary_comp["min_notional_lot_gap"]["unfillable_suppressed_by_symbol"].items():
            tot_sup_by_sym[sk] += int(sv)

        day_rows.append(
            {
                "utc_day": day,
                "utc_date": _utc_date_from_day(day),
                "strategy_id": sid,
                "spec_sha256": spec,
                "comparison_source": comparison_source,
                **primary_comp,
                "comparisons_by_tier": comparisons,
            }
        )

    totals = (
        {
            "day_count": len(day_rows),
            "comparison_source": comparison_source,
            "live_tier_usdt": live_tier_usdt,
            "reference_tier_usdt": primary_ref,
            "live_return_bps": amount(tot_live_ret),
            "shadow_return_bps": amount(tot_ref_ret),
            "total_return_diff_bps": amount(tot_live_ret - tot_ref_ret),
            "signal_parity_bps": amount(tot_sig),
            "min_notional_lot_gap_bps": amount(tot_lot),
            "slippage_and_fee_diff_bps": amount(tot_slip_fee),
            "funding_and_restart_diff_bps": amount(tot_fund_rst),
            "funding_bps": amount(tot_fund),
            "restart_bps": amount(tot_restart),
            "unattributed_bps": amount(tot_unattributed),
            "overlap_decisions": tot_overlap,
            "total_decisions": tot_decisions,
            "unfillable_suppressed_total": sum(tot_sup_by_sym.values()),
            "unfillable_suppressed_by_symbol": dict(sorted(tot_sup_by_sym.items())),
            "conservation_passed": (
                (tot_live_ret - tot_ref_ret)
                == (tot_sig + tot_lot + tot_slip_fee + tot_fund_rst + tot_unattributed)
            ),
        }
        if day_rows
        else None
    )
    return {
        "status": "AVAILABLE" if (day_rows or tier_summary) else "UNAVAILABLE",
        "live_source": live_source if day_rows else None,
        "comparison_source": comparison_source if day_rows else None,
        "live_tier_usdt": live_tier_usdt,
        "primary_reference_tier_usdt": primary_ref,
        "reference_tiers_usdt": ref_tiers,
        "shadow_tiers_summary": tier_summary,
        "days": day_rows,
        "totals": totals,
    }


def _build_live_vs_shadow_compat(four_way: dict[str, Any]) -> dict[str, Any] | None:
    """Build flat terminal-compatible live_vs_shadow summary from canonical 4-way attribution."""
    if four_way.get("status") != "AVAILABLE":
        return None
    days = four_way.get("days") or []
    if days:
        latest = days[0]
        sp = latest["signal_parity"]
        live_src = four_way.get("live_source")
        comp_src = four_way.get("comparison_source") or (
            "LIVE_EXECUTION" if live_src == "EXECUTION_WORKER" else live_src
        )
        return {
            "status": "AVAILABLE",
            "as_of_date": latest["utc_date"],
            "strategy_id": latest["strategy_id"],
            "live_source": live_src,
            "comparison_source": comp_src,
            "live_tier_usdt": latest["live_tier_usdt"],
            "reference_tier_usdt": latest["reference_tier_usdt"],
            "live_equity_usdt": latest["live_equity_usdt"],
            "shadow_equity_usdt": latest["shadow_equity_usdt"],
            "signal_parity": sp["parity_pct"],
            "signal_parity_pct": sp["signal_parity_pct"],
            "parity_status": sp["parity_status"],
            "overlap_decisions": sp["overlap_decisions"],
            "total_decisions": sp["total_decisions"],
            "min_notional_lot_gap": latest["min_notional_lot_gap"]["return_diff_usdt"],
            "slippage_and_fee_diff": latest["slippage_and_fee_diff"]["return_diff_usdt"],
            "funding_and_restart_diff": latest["funding_and_restart_diff"]["return_diff_usdt"],
            "funding_bps": latest["funding_bps"],
            "restart_bps": latest["restart_bps"],
            "unattributed_bps": latest["unattributed_bps"],
            "unattributed_usdt": latest["unattributed_usdt"],
            "signal_parity_return_diff_bps": sp["return_diff_bps"],
            "min_notional_lot_gap_bps": latest["min_notional_lot_gap"]["return_diff_bps"],
            "slippage_and_fee_diff_bps": latest["slippage_and_fee_diff"]["return_diff_bps"],
            "funding_and_restart_diff_bps": latest["funding_and_restart_diff"]["return_diff_bps"],
            "total_return_diff_bps": latest["total_return_diff_bps"],
            "unfillable_suppressed_total": latest["min_notional_lot_gap"][
                "live_unfillable_suppressed_total"
            ],
            "unfillable_suppressed_by_symbol": latest["min_notional_lot_gap"][
                "unfillable_suppressed_by_symbol"
            ],
            "conservation_passed": latest["conservation_passed"],
        }
    tiers = four_way.get("shadow_tiers_summary") or {}
    if not tiers:
        return None
    live_tier = four_way.get("live_tier_usdt") or "500"
    ref_tier = four_way.get("primary_reference_tier_usdt") or "5000"
    live_info = tiers.get(live_tier) or {}
    ref_info = tiers.get(ref_tier) or {}
    live_src = four_way.get("live_source")
    comp_src = four_way.get("comparison_source") or (
        "LIVE_EXECUTION" if live_src == "EXECUTION_WORKER" else live_src
    )
    return {
        "status": "AVAILABLE",
        "as_of_date": None,
        "strategy_id": live_info.get("strategy_id") or ref_info.get("strategy_id"),
        "live_source": live_src,
        "comparison_source": comp_src,
        "live_tier_usdt": live_tier,
        "reference_tier_usdt": ref_tier,
        "live_equity_usdt": live_info.get("latest_equity_usdt"),
        "shadow_equity_usdt": ref_info.get("latest_equity_usdt"),
        "signal_parity": None,
        "signal_parity_pct": None,
        "parity_status": "NO_OVERLAP",
        "overlap_decisions": 0,
        "total_decisions": 0,
        "min_notional_lot_gap": None,
        "slippage_and_fee_diff": None,
        "funding_and_restart_diff": None,
        "funding_bps": None,
        "restart_bps": None,
        "unattributed_bps": None,
        "unattributed_usdt": None,
        "conservation_passed": None,
    }


def _read_scorecard_lanes(config, *, symbol: str | None = None, strategy_id: str | None = None):
    baseline: list[dict[str, Any]] = []
    shadow_v2: list[dict[str, Any]] = []
    reconciled_trades: list[dict[str, Any]] = []
    try:
        with source(config, "prospective_scorecard") as db:
            rows = db.execute(
                """SELECT sample_id,symbol,tick_utc,source_card_id,strategy_id,market_status,
                          direction,entry_price,invalidation_price,target_price,eligibility_reason,
                          outcome_status,completed_utc,mfe_bps,mae_bps,hypothetical_net_return_bps,outcome_basis
                   FROM prospective_signals_and_outcomes
                   WHERE eligibility_reason<>'W2C_SHADOW_SIGNAL'
                     AND (? IS NULL OR symbol=?)
                     AND (? IS NULL OR strategy_id=?)
                   ORDER BY created_utc DESC LIMIT 200""",
                (symbol, symbol, strategy_id, strategy_id),
            ).fetchall()
            for r in rows:
                baseline.append(
                    {
                        "sample_id": r["sample_id"],
                        "symbol": r["symbol"],
                        "source_card_id": r["source_card_id"],
                        "strategy_id": r["strategy_id"],
                        "market_status": r["market_status"],
                        "direction": r["direction"],
                        "entry_price": amount(r["entry_price"]),
                        "invalidation_price": amount(r["invalidation_price"]),
                        "target_price": amount(r["target_price"]),
                        "outcome_status": r["outcome_status"],
                        "completed_utc": r["completed_utc"],
                        "mfe_bps": amount(r["mfe_bps"]),
                        "mae_bps": amount(r["mae_bps"]),
                        "hypothetical_net_return_bps": amount(r["hypothetical_net_return_bps"]),
                        "outcome_basis": r["outcome_basis"],
                    }
                )

            if sqlite_table_exists(db, SHADOW_OBSERVATIONS_TABLE):
                srows = db.execute(
                    f"""SELECT * FROM {SHADOW_OBSERVATIONS_TABLE}
                        WHERE (? IS NULL OR symbol=?)
                          AND (? IS NULL OR strategy_id=?)
                        ORDER BY cycle_ms DESC, revision DESC LIMIT 200""",
                    (symbol, symbol, strategy_id, strategy_id),
                ).fetchall()
                for sr in srows:
                    data = dict(sr)
                    if compute_shadow_payload_sha256(data) != data["payload_sha256"]:
                        raise ValueError("SHADOW_OBSERVATION_DIGEST")
                    shadow_v2.append(
                        {
                            "observation_id": data["observation_id"],
                            "episode_id": data["episode_id"],
                            "revision": data["revision"],
                            "symbol": data["symbol"],
                            "strategy_id": data["strategy_id"],
                            "strategy_version": data["strategy_version"],
                            "spec_sha256": data["spec_sha256"],
                            "observation_mode": data["observation_mode"],
                            "decision_kind": data["decision_kind"],
                            "direction": data["direction"],
                            "entry_price": amount(data["entry_price"]),
                            "stop_price": amount(data["stop_price"]),
                            "exit_policy": (
                                json.loads(data["exit_policy_json"])
                                if data["exit_policy_json"] is not None
                                else None
                            ),
                            "execution_hint": (
                                json.loads(data["execution_hint_json"])
                                if data["execution_hint_json"] is not None
                                else None
                            ),
                            "batch_sync_count": data["batch_sync_count"],
                            "outcome_status": data["outcome_status"],
                            "completed_ms": data["completed_ms"],
                            "mfe_bps": amount(data["mfe_bps"]),
                            "mae_bps": amount(data["mae_bps"]),
                            "hypothetical_net_return_bps": amount(
                                data["hypothetical_net_return_bps"]
                            ),
                            "outcome_basis": data["outcome_basis"],
                        }
                    )

            trows = db.execute(
                """SELECT trade_id,linked_sample_id,symbol,side,entry_utc,exit_utc,
                          realized_net_pnl_usdt,source
                   FROM actual_trades_reconciliation
                   WHERE (? IS NULL OR symbol=?)
                   ORDER BY exit_utc DESC LIMIT 200""",
                (symbol, symbol),
            ).fetchall()
            for tr in trows:
                reconciled_trades.append(
                    {
                        "trade_id": tr["trade_id"],
                        "linked_sample_id": tr["linked_sample_id"],
                        "symbol": tr["symbol"],
                        "side": tr["side"],
                        "entry_utc": tr["entry_utc"],
                        "exit_utc": tr["exit_utc"],
                        "realized_net_pnl_usdt": amount(tr["realized_net_pnl_usdt"]),
                        "source": tr["source"],
                    }
                )
        return "AVAILABLE", baseline, shadow_v2, reconciled_trades
    except READ_ERRORS:
        return "UNAVAILABLE", [], [], []


def _read_manual_journal(
    config,
    *,
    symbol: str | None = None,
    episode_id: str | None = None,
    limit: int = 100,
) -> tuple[str, list[dict[str, Any]]]:
    path = config.state_root / "operator/manual_trade_journal.sqlite"
    if not path.exists():
        return "UNAVAILABLE", []
    try:
        with open_readonly_sqlite(
            path,
            app_id=MANUAL_JOURNAL_APP_ID,
            user_version=1,
            require_delete_journal=True,
            row_factory=sqlite3.Row,
            timeout=1,
            begin=True,
        ) as db:
            rows = db.execute(
                """SELECT seq,event_id,trade_id,event_kind,symbol,linked_card_id,
                          linked_episode_id,linkage_type,reported_venue_ms,payload
                   FROM trade_events
                   WHERE (? IS NULL OR symbol=?)
                     AND (? IS NULL OR linked_episode_id=?)
                   ORDER BY reported_venue_ms DESC, seq DESC LIMIT ?""",
                (symbol, symbol, episode_id, episode_id, limit),
            ).fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            payload = json.loads(r["payload"])
            raw_note = payload.get("note", "")
            items.append(
                {
                    "event_id": r["event_id"],
                    "trade_id": r["trade_id"],
                    "event_kind": r["event_kind"],
                    "symbol": r["symbol"],
                    "direction": payload.get("direction"),
                    "linked_card_id": r["linked_card_id"],
                    "linked_episode_id": r["linked_episode_id"],
                    "linkage_type": r["linkage_type"],
                    "rule_adherence_tag": payload.get("rule_adherence_tag"),
                    "reported_venue_ms": r["reported_venue_ms"],
                    "entry_price": amount(payload.get("entry_price")),
                    "exit_price": amount(payload.get("exit_price")),
                    "realized_pnl_usdt": amount(payload.get("realized_pnl_usdt")),
                    "fees_usdt": amount(payload.get("fees_usdt")),
                    "funding_usdt": amount(payload.get("funding_usdt")),
                    "note": sanitize_text(raw_note, max_len=500),
                }
            )
        return "AVAILABLE", items
    except READ_ERRORS:
        return "UNAVAILABLE", []


def _read_exchange_history(
    config, *, symbol: str | None = None, limit: int = 200
) -> tuple[str, dict[str, Any]]:
    candidates: tuple[Path, ...] = (
        config.state_root / "operator/exchange_history.sqlite",
        config.state_root / "radar/exchange_history.sqlite",
    )
    path = next((p for p in candidates if p.exists()), None)
    if path is None:
        return "UNAVAILABLE", {
            "status": "UNAVAILABLE",
            "trade_count": 0,
            "realized_pnl_by_asset": {},
            "fees_by_asset": {},
            "funding_by_asset": {},
            "trades": [],
        }
    try:
        with open_readonly_sqlite(
            path,
            app_id=EXCHANGE_HISTORY_APP_ID,
            require_delete_journal=True,
            row_factory=sqlite3.Row,
            timeout=1,
            begin=True,
        ) as db:
            trows = db.execute(
                """SELECT symbol,trade_id,order_id,time_ms,side,price,quantity,
                          realized_pnl,margin_asset,commission,commission_asset
                   FROM user_trades
                   WHERE (? IS NULL OR symbol=?)
                   ORDER BY time_ms DESC LIMIT ?""",
                (symbol, symbol, limit),
            ).fetchall()
            irows = db.execute(
                """SELECT symbol,income_type,transaction_id,time_ms,asset,amount,trade_id
                   FROM income
                   WHERE (? IS NULL OR symbol=?)
                   ORDER BY time_ms DESC LIMIT ?""",
                (symbol, symbol, limit),
            ).fetchall()

        pnl_by_asset: dict[str, Decimal] = defaultdict(Decimal)
        fees_by_asset: dict[str, Decimal] = defaultdict(Decimal)
        funding_by_asset: dict[str, Decimal] = defaultdict(Decimal)
        trades_out: list[dict[str, Any]] = []
        for t in trows:
            pnl_by_asset[t["margin_asset"]] += Decimal(t["realized_pnl"])
            fees_by_asset[t["commission_asset"]] += Decimal(t["commission"])
            trades_out.append(
                {
                    "symbol": t["symbol"],
                    "trade_id": t["trade_id"],
                    "order_id": t["order_id"],
                    "time_ms": t["time_ms"],
                    "side": t["side"],
                    "price": amount(t["price"]),
                    "quantity": amount(t["quantity"]),
                    "realized_pnl": amount(t["realized_pnl"]),
                    "margin_asset": t["margin_asset"],
                    "commission": amount(t["commission"]),
                    "commission_asset": t["commission_asset"],
                }
            )
        for inc in irows:
            if inc["income_type"] == "FUNDING_FEE":
                funding_by_asset[inc["asset"]] += Decimal(inc["amount"])

        return "AVAILABLE", {
            "status": "AVAILABLE",
            "trade_count": len(trades_out),
            "realized_pnl_by_asset": {k: amount(v) for k, v in sorted(pnl_by_asset.items())},
            "fees_by_asset": {k: amount(v) for k, v in sorted(fees_by_asset.items())},
            "funding_by_asset": {k: amount(v) for k, v in sorted(funding_by_asset.items())},
            "trades": trades_out,
        }
    except READ_ERRORS:
        return "UNAVAILABLE", {
            "status": "UNAVAILABLE",
            "trade_count": 0,
            "realized_pnl_by_asset": {},
            "fees_by_asset": {},
            "funding_by_asset": {},
            "trades": [],
        }


def _card_to_episode_map(config) -> dict[str, str]:
    mapping: dict[str, str] = {}
    try:
        with source(config, "decision") as db:
            rows = db.execute(
                "SELECT id, episode_id FROM cards WHERE episode_id IS NOT NULL"
            ).fetchall()
            for r in rows:
                mapping[r["id"]] = r["episode_id"]
    except READ_ERRORS:
        pass
    return mapping


def scorecard_summary(
    config,
    now_ms: int,
    *,
    symbol: str | None = None,
    strategy_id: str | None = None,
    include_shadow: bool = True,
) -> dict[str, Any]:
    sc_status, baseline, shadow_v2, reconciled = _read_scorecard_lanes(
        config, symbol=symbol, strategy_id=strategy_id
    )
    shadow_list = shadow_v2 if include_shadow else []
    exec_lift = ExecutionReader(config.execution_db).read_execution_lift(symbol=symbol)

    def _lane_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
        counts: dict[str, int] = defaultdict(int)
        for row in rows:
            counts[row["outcome_status"]] += 1
        return {
            "total": len(rows),
            "pending": counts["PENDING"],
            "completed": counts["COMPLETED"],
            "expired": counts["EXPIRED"],
            "ambiguous": counts["AMBIGUOUS"],
            "strategies": sorted({r["strategy_id"] for r in rows}),
        }

    overall_status = (
        "AVAILABLE" if (sc_status == "AVAILABLE" or exec_lift["status"] == "AVAILABLE") else "UNAVAILABLE"
    )
    return envelope(
        ["prospective_scorecard", "trade_execution"],
        now_ms if overall_status == "AVAILABLE" else None,
        status=overall_status,
        baseline={"summary": _lane_stats(baseline), "signals": baseline[:50]},
        shadow_v2={"summary": _lane_stats(shadow_list), "observations": shadow_list[:50]},
        reconciled_trades=reconciled[:50],
        execution_lift=exec_lift,
    )


def attribution(
    config,
    store: TerminalStore,
    now_ms: int,
    *,
    symbol: str | None = None,
    episode_id: str | None = None,
    strategy_id: str | None = None,
    reference_tier: str | None = None,
) -> dict[str, Any]:
    """Full attribution separating baseline, shadow V2, execution_lift, manual tweaks, AI advice, exchange history, and 4-way portfolio attribution."""
    sc_status, baseline, shadow_v2, reconciled = _read_scorecard_lanes(
        config, symbol=symbol, strategy_id=strategy_id
    )
    mj_status, manual_events = _read_manual_journal(
        config, symbol=symbol, episode_id=episode_id, limit=100
    )
    eh_status, exchange_hist = _read_exchange_history(config, symbol=symbol, limit=200)
    exec_lift = ExecutionReader(config.execution_db).read_execution_lift(
        symbol=symbol, episode_id=episode_id
    )
    four_way = _compute_daily_four_way_attribution(
        config,
        now_ms,
        symbol=symbol,
        strategy_id=strategy_id,
        reference_tier=reference_tier,
    )
    live_vs_shadow = _build_live_vs_shadow_compat(four_way)
    mem = StructuredMemory(store)
    ai_runs = mem.list_ai_runs(episode_id=episode_id, symbol=symbol, limit=100)
    card_to_ep = _card_to_episode_map(config)

    episodes: dict[str, dict[str, Any]] = {}

    def _bucket(ep_id: str) -> dict[str, Any]:
        return episodes.setdefault(
            ep_id,
            {
                "episode_id": ep_id,
                "prospective_baseline_ids": [],
                "shadow_v2_observation_ids": [],
                "execution_lift_pair_ids": [],
                "manual_journal_trade_ids": [],
                "ai_run_ids": [],
                "reconciled_trade_ids": [],
            },
        )

    sample_to_ep: dict[str, str] = {}
    for item in baseline:
        ep = card_to_ep.get(item["source_card_id"])
        if ep is not None:
            sample_to_ep[item["sample_id"]] = ep
            if episode_id is None or ep == episode_id:
                _bucket(ep)["prospective_baseline_ids"].append(item["sample_id"])

    for item in shadow_v2:
        ep = item["episode_id"]
        if episode_id is None or ep == episode_id:
            _bucket(ep)["shadow_v2_observation_ids"].append(item["observation_id"])

    for item in exec_lift.get("records", []):
        ep = item.get("episode_id")
        if ep is not None and (episode_id is None or ep == episode_id):
            _bucket(ep)["execution_lift_pair_ids"].append(item["pair_id"])

    for item in manual_events:
        ep = item["linked_episode_id"]
        if ep is not None and (episode_id is None or ep == episode_id):
            bucket = _bucket(ep)
            if item["trade_id"] not in bucket["manual_journal_trade_ids"]:
                bucket["manual_journal_trade_ids"].append(item["trade_id"])

    for item in ai_runs:
        ep = item["linked_episode_id"]
        if ep is not None and (episode_id is None or ep == episode_id):
            _bucket(ep)["ai_run_ids"].append(item["run_id"])

    for item in reconciled:
        ep = sample_to_ep.get(item["linked_sample_id"] or "")
        if ep is not None and (episode_id is None or ep == episode_id):
            _bucket(ep)["reconciled_trade_ids"].append(item["trade_id"])

    stores = [
        "prospective_scorecard",
        "trade_execution",
        "manual_trade_journal",
        "terminal_app",
        "exchange_history",
    ]
    any_available = (
        sc_status == "AVAILABLE"
        or exec_lift["status"] == "AVAILABLE"
        or mj_status == "AVAILABLE"
        or eh_status == "AVAILABLE"
        or four_way["status"] == "AVAILABLE"
        or bool(ai_runs)
    )
    return envelope(
        stores,
        now_ms if any_available else None,
        status="AVAILABLE" if any_available else "UNAVAILABLE",
        components={
            "prospective_baseline": {
                "status": sc_status,
                "count": len(baseline),
                "records": baseline[:50],
            },
            "shadow_v2_variant": {
                "status": sc_status,
                "count": len(shadow_v2),
                "records": shadow_v2[:50],
            },
            "execution_lift": exec_lift,
            "portfolio_four_way_attribution": four_way,
            "live_vs_shadow": live_vs_shadow,
            "manual_journal_tweaks": {
                "status": mj_status,
                "count": len(manual_events),
                "records": manual_events[:50],
            },
            "ai_advice": {
                "status": "AVAILABLE" if ai_runs else "UNAVAILABLE",
                "count": len(ai_runs),
                "records": ai_runs[:50],
            },
            "exchange_history": exchange_hist,
            "reconciled_actual_trades": {
                "status": sc_status,
                "count": len(reconciled),
                "records": reconciled[:50],
            },
        },
        daily_portfolio_attribution=four_way,
        live_vs_shadow=live_vs_shadow,
        linked_episodes=sorted(episodes.values(), key=lambda x: x["episode_id"]),
    )
