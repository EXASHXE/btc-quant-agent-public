"""Strategy-agnostic opportunity projection combining eligible B2 cards and V2/L4 Shadow observations."""

import json
from decimal import Decimal

from quant_core.model import digest
from quant_core.pilot1 import PILOT_STRATEGIES
from quant_core.shadow_v2 import (
    PORTFOLIO_SHADOW_CYCLES_TABLE,
    SHADOW_OBSERVATION_MODE,
    SHADOW_OBSERVATIONS_TABLE,
    compute_portfolio_cycle_payload_sha256,
    compute_shadow_payload_sha256,
)
from quant_core.strategy_b2_adapter import B2_STRATEGY_SPEC
from quant_transport.sqlite_util import sqlite_table_exists

from ..pilot1 import paper_opportunities, resolve_manifest_registry
from ..schemas import amount, envelope
from . import READ_ERRORS, source

STORE = "decision"
STORES = [STORE, "workspace_state", "radar_ops", "prospective_scorecard"]


def _geometry(plan):
    if not isinstance(plan, dict):
        return None
    output = {
        key: amount(plan[key])
        for key in (
            "entry_low",
            "entry_high",
            "hard_stop",
            "entry_price",
            "entry",
            "entry_reference",
            "unit_risk_usdt_per_base",
        )
        if key in plan
    }
    if isinstance(plan.get("targets"), list):
        output["targets"] = [
            {k: item[k] for k in ("label", "status") if k in item}
            | {k: amount(item[k]) for k in ("price", "fraction", "net_r") if k in item}
            for item in plan["targets"][:10]
        ]
    return output


def _link(config, episode_id, private):
    try:
        with source(config, "workspace_state") as db:
            row = db.execute(
                "SELECT state FROM watchlist WHERE episode_id=?", (episode_id,)
            ).fetchone()
        return {
            "watchlist_status": "AVAILABLE",
            "watchlist_linked": row is not None,
            "watchlist": row["state"] if row and private else None,
        }
    except READ_ERRORS:
        return {"watchlist_status": "UNAVAILABLE", "watchlist_linked": None, "watchlist": None}


def _advisory(config, card_id):
    try:
        with source(config, "radar_ops") as db:
            row = db.execute(
                """SELECT e.status,
                    CASE WHEN json_valid(c.advisory) THEN json_extract(c.advisory,'$.verification_status') END verification
                    FROM candidate_events e LEFT JOIN event_claims c USING(event_id)
                    WHERE e.source_card_id=? ORDER BY e.created_utc DESC LIMIT 1""",
                (card_id,),
            ).fetchone()
        return {
            "candidate_event_status": row["status"] if row else None,
            "advisory_status": row["verification"]
            if row and row["verification"] in ("VERIFIED", "REJECTED_FALLBACK")
            else "UNKNOWN",
        }
    except READ_ERRORS:
        return {"candidate_event_status": None, "advisory_status": "UNKNOWN"}


def _scorecard(config, card_id):
    try:
        with source(config, "prospective_scorecard") as db:
            row = db.execute(
                """SELECT sample_id,strategy_id,outcome_status FROM prospective_signals_and_outcomes
                                WHERE source_card_id=? AND eligibility_reason<>'W2C_SHADOW_SIGNAL'
                                ORDER BY created_utc DESC LIMIT 1""",
                (card_id,),
            ).fetchone()
        return dict(row) if row else None
    except READ_ERRORS:
        return None


def _read_b2_opportunities(config, now_ms, episode_id=None):
    items = []
    with source(config, STORE) as db:
        if episode_id is None:
            rows = db.execute(
                """SELECT c.id,c.symbol,c.as_of,c.episode_id,c.payload,c.payload_sha,
                (SELECT count(*) FROM cards r WHERE r.episode_id=c.episode_id AND r.as_of<=c.as_of) revision
                FROM cards c WHERE c.episode_id IS NOT NULL AND c.as_of<=?
                AND c.as_of=(SELECT max(r.as_of) FROM cards r WHERE r.episode_id=c.episode_id AND r.as_of<=?)
                ORDER BY c.as_of DESC LIMIT 100""",
                (now_ms, now_ms),
            ).fetchall()
        else:
            rows = db.execute(
                """SELECT c.id,c.symbol,c.as_of,c.episode_id,c.payload,c.payload_sha,
                (SELECT count(*) FROM cards r WHERE r.episode_id=c.episode_id AND r.as_of<=c.as_of) revision
                FROM cards c WHERE c.episode_id=? AND c.as_of<=? ORDER BY c.as_of DESC LIMIT 1""",
                (episode_id, now_ms),
            ).fetchall()
        for row in rows:
            card = json.loads(row["payload"])
            if (
                digest(card) != row["payload_sha"]
                or card["episode_id"] != row["episode_id"]
                or card["card_id"] != row["id"]
                or card["symbol"] != row["symbol"]
                or card["evaluated_ms"] != row["as_of"]
            ):
                raise ValueError("CARD_DIGEST_OR_BINDING")
            if (
                not config.allow_fixture_market
                and card.get("evidence") != "PERSONAL_PUBLIC_MARKET_GENUINE"
            ):
                continue
            if row["symbol"] not in config.symbols:
                continue
            ep = card.get("episode") or {}
            if ep.get("episode_id") != row["episode_id"] or ep.get("symbol") != row["symbol"]:
                raise ValueError("EPISODE_BINDING")
            expires = ep.get("expires_at_ms")
            geometry = _geometry(card.get("plan"))
            has_targets = bool(geometry and geometry.get("targets"))
            strategy_id = card.get("strategy")
            spec_sha = (
                card.get("spec_sha256")
                or (B2_STRATEGY_SPEC.spec_sha256 if strategy_id == "B2_TREND_SETUP_V1" else None)
            )
            item = {
                "episode_id": row["episode_id"],
                "revision": row["revision"],
                "card_id": row["id"],
                "symbol": row["symbol"],
                "market_status": card["market_status"],
                "episode_state": card.get("episode_state"),
                "strategy_id": strategy_id,
                "strategy_version": str(card.get("strategy_version", "1")),
                "spec_sha256": spec_sha,
                "observation_mode": "ELIGIBLE",
                "direction": ep.get("direction"),
                "family": ep.get("family"),
                "expiry_ms": expires,
                "expired": expires <= now_ms if type(expires) is int else None,
                "geometry": geometry,
                "exit_policy": {
                    "policy_kind": "FIXED_TP_SL" if has_targets else "DYNAMIC_STOP_ONLY",
                    "has_fixed_tp": has_targets,
                    "hard_stop_required": True,
                    "summary": "FIXED_TP_SL" if has_targets else "DYNAMIC_STOP_ONLY",
                },
                "execution_hint": {
                    "profile": "TAKER",
                    "ttl_ms": None,
                    "fallback_to_taker": False,
                },
                "filter_meta": {},
                "batch_sync_count": 1 if ep.get("direction") in ("LONG", "SHORT") else 0,
                "as_of_ms": row["as_of"],
                "freshness_status": "STALE"
                if now_ms - row["as_of"] > config.market_ttl_ms
                else "AVAILABLE",
                "source_publication_sha256": (card.get("evaluation_receipt") or {}).get(
                    "source_publication_sha256"
                ),
            }
            if episode_id is not None:
                item["evidence"] = {
                    key: ep[key]
                    for key in (
                        "frozen_at_ms",
                        "earliest_trigger_open_ms",
                        "trigger_deadline_ms",
                    )
                    if key in ep
                }
                item["evidence"]["structural_invalidation"] = amount(
                    ep.get("structural_invalidation")
                )
                for name, bar in (
                    ("setup", ep.get("signal_k")),
                    ("trigger", card.get("trigger")),
                ):
                    item["evidence"][name] = (
                        {
                            "open_ms": bar["open_ms"],
                            "end_ms": bar["end_ms"],
                            **{
                                field: amount(bar[field])
                                for field in ("open", "high", "low", "close", "volume")
                            },
                        }
                        if isinstance(bar, dict)
                        else None
                    )
                item["journal_link"] = {"card_id": row["id"], "episode_id": row["episode_id"]}
            items.append(item)

    # Compute causal batch_sync_count for same-direction B2 cards evaluated at the same as_of_ms.
    if episode_id is None and items:
        counts: dict[tuple[int, str], int] = {}
        for item in items:
            if item["direction"] in ("LONG", "SHORT"):
                key = (item["as_of_ms"], item["direction"])
                counts[key] = counts.get(key, 0) + 1
        for item in items:
            if item["direction"] in ("LONG", "SHORT"):
                item["batch_sync_count"] = counts[(item["as_of_ms"], item["direction"])]
    return items


def _read_shadow_v2_opportunities(config, now_ms, episode_id=None):
    items = []
    with source(config, "prospective_scorecard") as db:
        if not sqlite_table_exists(db, SHADOW_OBSERVATIONS_TABLE):
            return items
        if episode_id is None:
            rows = db.execute(
                f"""SELECT o.* FROM {SHADOW_OBSERVATIONS_TABLE} o
                    WHERE o.cycle_ms<=?
                      AND o.revision=(
                          SELECT max(r.revision) FROM {SHADOW_OBSERVATIONS_TABLE} r
                          WHERE r.strategy_id=o.strategy_id
                            AND r.strategy_version=o.strategy_version
                            AND r.spec_sha256=o.spec_sha256
                            AND r.episode_id=o.episode_id
                            AND r.cycle_ms<=?
                      )
                    ORDER BY o.cycle_ms DESC, o.revision DESC LIMIT 100""",
                (now_ms, now_ms),
            ).fetchall()
        else:
            rows = db.execute(
                f"""SELECT o.* FROM {SHADOW_OBSERVATIONS_TABLE} o
                    WHERE o.episode_id=? AND o.cycle_ms<=?
                    ORDER BY o.cycle_ms DESC, o.revision DESC LIMIT 1""",
                (episode_id, now_ms),
            ).fetchall()

        for row in rows:
            data = dict(row)
            if data["observation_mode"] != SHADOW_OBSERVATION_MODE:
                raise ValueError("SHADOW_OBSERVATION_MODE_INVALID")
            if compute_shadow_payload_sha256(data) != data["payload_sha256"]:
                raise ValueError("SHADOW_OBSERVATION_DIGEST")
            if data["symbol"] not in config.symbols:
                continue
            tp_targets = json.loads(data["tp_targets_json"])
            exit_policy = (
                json.loads(data["exit_policy_json"])
                if data["exit_policy_json"] is not None
                else None
            )
            execution_hint = (
                json.loads(data["execution_hint_json"])
                if data["execution_hint_json"] is not None
                else None
            )
            filter_meta = json.loads(data["filter_meta_json"])
            expires = data["expiry_ms"]
            # Shadow lane observations are NEVER promoted to EXECUTABLE.
            market_status = "NO_SETUP" if data["decision_kind"] == "NO_ACTION" else "WATCH"
            episode_state = (
                "TRIGGERED"
                if data["decision_kind"] in ("ENTRY_INTENT", "EXIT_INTENT", "MODIFY_STOP_INTENT")
                else "CANDIDATE"
            )
            geometry = {
                "entry_price": amount(data["entry_price"]),
                "hard_stop": amount(data["stop_price"]),
                "targets": [
                    {
                        "label": str(t.get("label") or f"TP{idx + 1}"),
                        "price": amount(t["price"]),
                        "fraction": amount(t["fraction"]),
                    }
                    for idx, t in enumerate(tp_targets[:10])
                    if isinstance(t, dict) and "price" in t and "fraction" in t
                ],
            }
            item = {
                "episode_id": data["episode_id"],
                "revision": data["revision"],
                "card_id": data["observation_id"],
                "symbol": data["symbol"],
                "market_status": market_status,
                "episode_state": episode_state,
                "decision_kind": data["decision_kind"],
                "strategy_id": data["strategy_id"],
                "strategy_version": data["strategy_version"],
                "spec_sha256": data["spec_sha256"],
                "artifact_sha256": data["artifact_sha256"],
                "observation_mode": SHADOW_OBSERVATION_MODE,
                "direction": data["direction"],
                "family": data["decision_kind"],
                "expiry_ms": expires,
                "expired": expires <= now_ms if type(expires) is int else False,
                "geometry": geometry,
                "exit_policy": exit_policy,
                "execution_hint": execution_hint,
                "filter_meta": filter_meta,
                "batch_sync_count": data["batch_sync_count"],
                "requested_risk_fraction": amount(data["requested_risk_fraction"]),
                "as_of_ms": data["cycle_ms"],
                "freshness_status": "STALE"
                if now_ms - data["cycle_ms"] > config.market_ttl_ms
                else "AVAILABLE",
                "source_publication_sha256": data["source_publication_sha256"],
                "candidate_event_status": None,
                "advisory_status": "UNKNOWN",
            }
            plugin = PILOT_STRATEGIES.get(data["strategy_id"])
            if plugin is not None and data["spec_sha256"] == plugin.digest:
                item["paper"] = plugin.paper
                item["governance_ceiling"] = plugin.spec_v2.governance_ceiling
            if episode_id is not None:
                item["evidence"] = {
                    "decision_kind": data["decision_kind"],
                    "bar_cutoff_ms": data["bar_cutoff_ms"],
                    "artifact_sha256": data["artifact_sha256"],
                    "state_sha256": data["state_sha256"],
                    "structural_invalidation": amount(data["stop_price"]),
                    "exit_policy": exit_policy,
                    "execution_hint": execution_hint,
                    "filter_meta": filter_meta,
                }
                item["journal_link"] = {
                    "card_id": data["observation_id"],
                    "episode_id": data["episode_id"],
                }
                item["scorecard_link"] = {
                    "sample_id": data["observation_id"],
                    "strategy_id": data["strategy_id"],
                    "outcome_status": data["outcome_status"],
                    "observation_mode": SHADOW_OBSERVATION_MODE,
                }
            items.append(item)
    return items


def _read_portfolio_shadow_v4_opportunities(config, now_ms, episode_id=None):
    items = []
    registry = None
    try:
        registry = resolve_manifest_registry(config)
    except (OSError, ValueError, KeyError, TypeError):
        registry = None
    manifest_by_key = (
        {
            (m.strategy_id, m.spec_sha256): m.manifest
            for m in registry.all_plugins
        }
        if registry is not None
        else {}
    )
    with source(config, "prospective_scorecard") as db:
        if not sqlite_table_exists(db, PORTFOLIO_SHADOW_CYCLES_TABLE):
            return items
        rows = db.execute(
            f"""SELECT c.* FROM {PORTFOLIO_SHADOW_CYCLES_TABLE} c
                WHERE c.cycle_ms<=?
                  AND c.cycle_ms=(
                      SELECT max(r.cycle_ms) FROM {PORTFOLIO_SHADOW_CYCLES_TABLE} r
                      WHERE r.strategy_id=c.strategy_id
                        AND r.strategy_version=c.strategy_version
                        AND r.spec_sha256=c.spec_sha256
                        AND r.cycle_ms<=?
                  )
                ORDER BY c.cycle_ms DESC LIMIT 50""",
            (now_ms, now_ms),
        ).fetchall()
        for row in rows:
            data = dict(row)
            if data["observation_mode"] != SHADOW_OBSERVATION_MODE:
                raise ValueError("SHADOW_OBSERVATION_MODE_INVALID")
            if compute_portfolio_cycle_payload_sha256(data) != data["payload_sha256"]:
                raise ValueError("SHADOW_PORTFOLIO_CYCLE_DIGEST")
            weights = json.loads(data["target_weights_json"])
            stops = json.loads(data["catastrophe_stops_json"])
            m_obj = manifest_by_key.get((data["strategy_id"], data["spec_sha256"]))
            for sym, raw_w in sorted(weights.items()):
                if sym not in config.symbols:
                    continue
                ep_id = f"shv4:{data['strategy_id']}:{sym}:{data['bar_cutoff_ms']}"
                if episode_id is not None and episode_id != ep_id:
                    continue
                w = Decimal(str(raw_w))
                direction = "LONG" if w > 0 else ("SHORT" if w < 0 else None)
                # Hard deterministic-over-AI rule: shadow observations are NEVER EXECUTABLE.
                market_status = "WATCH" if direction is not None else "NO_SETUP"
                item = {
                    "episode_id": ep_id,
                    "revision": 1,
                    "card_id": data["observation_id"],
                    "symbol": sym,
                    "market_status": market_status,
                    "episode_state": "TRIGGERED" if direction is not None else "CANDIDATE",
                    "decision_kind": "PORTFOLIO_TARGET_WEIGHT",
                    "strategy_id": data["strategy_id"],
                    "strategy_version": data["strategy_version"],
                    "spec_sha256": data["spec_sha256"],
                    "artifact_sha256": data["artifact_sha256"],
                    "observation_mode": SHADOW_OBSERVATION_MODE,
                    "direction": direction,
                    "target_weight": str(raw_w),
                    "gross_leverage": data["gross_leverage"],
                    "decision_sha256": data["decision_sha256"],
                    "family": "PORTFOLIO_TARGET_WEIGHT",
                    "expiry_ms": None,
                    "expired": False,
                    "geometry": {
                        "entry_price": None,
                        "hard_stop": amount(stops.get(sym)),
                        "targets": [],
                    },
                    "exit_policy": {
                        "policy_kind": "CATASTROPHE_ALGO_SL_V4",
                        "has_fixed_tp": False,
                        "hard_stop_required": True,
                    },
                    "execution_hint": {"profile": "TAKER", "ttl_ms": None, "fallback_to_taker": False},
                    "filter_meta": {
                        "gross_leverage": data["gross_leverage"],
                        "target_weight": str(raw_w),
                    },
                    "batch_sync_count": sum(1 for v in weights.values() if Decimal(str(v)) != 0),
                    "as_of_ms": data["cycle_ms"],
                    "freshness_status": (
                        "STALE" if now_ms - data["cycle_ms"] > config.market_ttl_ms else "AVAILABLE"
                    ),
                    "source_publication_sha256": data["source_publication_sha256"],
                    "candidate_event_status": None,
                    "advisory_status": "UNKNOWN",
                }
                if m_obj is not None:
                    item["governance_ceiling"] = m_obj.governance_ceiling
                    item["paper"] = False
                items.append(item)
    return items


def opportunities(config, now_ms, episode_id=None, *, private=False):
    b2_items = []
    shadow_items = []
    portfolio_shadow_items = []
    try:
        b2_items = _read_b2_opportunities(config, now_ms, episode_id)
    except READ_ERRORS:
        b2_items = []
    try:
        shadow_items = _read_shadow_v2_opportunities(config, now_ms, episode_id)
    except READ_ERRORS:
        shadow_items = []
    try:
        portfolio_shadow_items = _read_portfolio_shadow_v4_opportunities(config, now_ms, episode_id)
    except READ_ERRORS:
        portfolio_shadow_items = []

    # All SQLite handles close before further domain projections.
    for item in b2_items:
        item.update(_advisory(config, item["card_id"]))
        if episode_id is not None:
            item.update(_link(config, item["episode_id"], private))
            item["scorecard_link"] = _scorecard(config, item["card_id"])
    for item in (*shadow_items, *portfolio_shadow_items):
        if episode_id is not None:
            item.update(_link(config, item["episode_id"], private))

    try:
        paper = paper_opportunities(config, now_ms, episode_id)
    except READ_ERRORS:
        paper = []
    merged = sorted(
        [*b2_items, *shadow_items, *portfolio_shadow_items, *paper],
        key=lambda i: (i["as_of_ms"], i["observation_mode"] == "ELIGIBLE", i["episode_id"]),
        reverse=True,
    )
    stamp = max((i["as_of_ms"] for i in merged), default=None)
    if episode_id is not None:
        return envelope(
            STORES,
            stamp,
            now_ms=now_ms,
            ttl_ms=config.market_ttl_ms,
            opportunity=merged[0] if merged else None,
        )
    return envelope(
        STORES, stamp, now_ms=now_ms, ttl_ms=config.market_ttl_ms, opportunities=merged
    )
