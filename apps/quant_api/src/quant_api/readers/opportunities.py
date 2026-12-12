"""Bounded public B2 card projection; no private journal notes or actor IDs."""

import json

from quant_core.model import digest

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


def opportunities(config, now_ms, episode_id=None, *, private=False):
    try:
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
            items = []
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
                item = {
                    "episode_id": row["episode_id"],
                    "revision": row["revision"],
                    "card_id": row["id"],
                    "symbol": row["symbol"],
                    "market_status": card["market_status"],
                    "episode_state": card.get("episode_state"),
                    "strategy_id": card.get("strategy"),
                    "direction": ep.get("direction"),
                    "family": ep.get("family"),
                    "expiry_ms": expires,
                    "expired": expires <= now_ms if type(expires) is int else None,
                    "geometry": _geometry(card.get("plan")),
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
        # All SQLite handles close before further domain projections.
        for item in items:
            item.update(_advisory(config, item["card_id"]))
            if episode_id is not None:
                item.update(_link(config, item["episode_id"], private))
                item["scorecard_link"] = _scorecard(config, item["card_id"])
        stamp = max((i["as_of_ms"] for i in items), default=None)
        if episode_id is not None:
            return envelope(
                STORES,
                stamp,
                now_ms=now_ms,
                ttl_ms=config.market_ttl_ms,
                opportunity=items[0] if items else None,
            )
        return envelope(
            STORES, stamp, now_ms=now_ms, ttl_ms=config.market_ttl_ms, opportunities=items
        )
    except READ_ERRORS:
        return envelope(
            STORES, **({"opportunity": None} if episode_id is not None else {"opportunities": []})
        )
