"""Read-only attribution decomposition across baseline, shadow V2, execution_lift, manual journal, AI advice, and exchange history."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from ..agent.memory import StructuredMemory
from ..execution_store import ExecutionReader
from ..schemas import envelope
from ..terminal_store import TerminalStore
from ._attribution_four_way import (
    _BPS,
    _DEFAULT_REFERENCE_TIERS,
    _EPOCH_UTC,
    _ZERO,
    _bps_of,
    _build_live_vs_shadow_compat,
    _compute_daily_four_way_attribution,
    _decompose_four_way_day,
    _read_live_v4_daily,
    _read_shadow_v4_daily,
    _utc_date_from_day,
)
from ._attribution_sources import (
    MANUAL_JOURNAL_APP_ID,
    _card_to_episode_map,
    _read_exchange_history,
    _read_manual_journal,
    _read_scorecard_lanes,
)

__all__ = [
    "MANUAL_JOURNAL_APP_ID",
    "_BPS",
    "_DEFAULT_REFERENCE_TIERS",
    "_EPOCH_UTC",
    "_ZERO",
    "_bps_of",
    "_build_live_vs_shadow_compat",
    "_card_to_episode_map",
    "_compute_daily_four_way_attribution",
    "_decompose_four_way_day",
    "_read_exchange_history",
    "_read_live_v4_daily",
    "_read_manual_journal",
    "_read_scorecard_lanes",
    "_read_shadow_v4_daily",
    "_utc_date_from_day",
    "attribution",
    "scorecard_summary",
]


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
        "AVAILABLE"
        if (sc_status == "AVAILABLE" or exec_lift["status"] == "AVAILABLE")
        else "UNAVAILABLE"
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
