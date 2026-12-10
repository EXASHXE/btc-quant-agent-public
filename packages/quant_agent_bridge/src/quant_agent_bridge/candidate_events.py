"""Classify bound deterministic market cards, Radar V2 observations, and scan transitions."""

import re
from decimal import Decimal, InvalidOperation

from quant_core.collector import (
    GENUINE,
    ORIGIN_FIXTURE,
    ORIGIN_GENUINE,
    ORIGIN_LOOPBACK,
    QA,
    completed_end,
)
from quant_core.model import CARD, digest
from quant_core.monitoring_contracts import (
    CANDIDATE_SCHEMA,
    MARKET_STATUSES,
    CandidateEventV1,
    MarketSnapshotV1,
    RadarSnapshotV1,
    utc_milliseconds,
    utc_timestamp,
)
from quant_transport.routes import DAILY_USE_SYMBOLS, SYMBOLS, is_symbol

from .context_reader import canonical_sha256, read_card_context, validate_query_response

MAX_COMPARISON_AGE_MS = 30 * 60_000
CARD_LANES = {ORIGIN_GENUINE: ("GENUINE", GENUINE),
              ORIGIN_FIXTURE: ("SYNTHETIC", QA), ORIGIN_LOOPBACK: ("SYNTHETIC", QA)}

TRANSITION_POLICY = "S5_IMMUTABLE_B2_TRANSITIONS_V1"
MATERIAL_INVALIDATIONS = frozenset({"STRUCTURAL_INVALIDATION", "MISSED_NO_CHASE", "OPPOSING_4H_REGIME"})
ROUTINE_WATCH = frozenset({
    "INDEPENDENT_15M_PENDING",
    "WICK_ONLY_BREAKOUT",
    "TRIGGER_BODY_NOT_CONFIRMED",
    "OUTSIDE_ENTRY_ZONE",
})
SCAN_PLAN_MAX_AGE_MS = 240_000
SUMMARY_MS = 14_400_000
_DIGEST_RE = re.compile(r"[a-f0-9]{64}")


def _bound_snapshot(card, response):
    receipt = card.get("evaluation_receipt") or {}
    lane = CARD_LANES.get(receipt.get("source_origin"))
    observed = receipt.get("source_published_venue_ms")
    cutoff = receipt.get("bar_cutoff_venue_ms")
    evaluated = card.get("evaluated_ms")
    symbol = card.get("symbol")
    if (card.get("schema") != CARD or card.get("strategy_evaluated") is not True
            or not is_symbol(symbol) or lane is None or card.get("market_status") not in MARKET_STATUSES
            or not card.get("evidence") == receipt.get("source_lane") == lane[1]
            or any(type(stamp) is not int for stamp in (cutoff, observed, evaluated))
            or not 0 < cutoff <= observed <= evaluated):
        return None
    checked = validate_query_response(response, card=card, card_lane=lane[0], symbols=(symbol,))
    context = checked["context"]
    if context is None:
        return None
    features = context["features"]
    regime = features["regime"]
    flow = features["flow"]
    flow_values = flow["values"] if flow["status"] == "OK" else {}
    cue = flow_values.get("latest_1h_sfp_status")
    sweep = None
    if cue == "SFP_CONFIRMED":
        sweep = flow_values["latest_1h_sfp_side"]
    elif cue in ("NO_RAW_SFP", "SFP_CLOSE_POSITION_REJECTED"):
        sweep = "NONE"
    snapshot = RadarSnapshotV1(
        context_sha256=canonical_sha256(context),
        source_sha256=context["source_sha"],
        context_status=context["context_status"],
        regime=regime["values"]["regime_1d_4h"] if regime["status"] == "OK" else None,
        flow_end_utc=utc_timestamp(flow["event_ms"]) if sweep is not None else None,
        liquidity_sweep=sweep,
    )
    return snapshot


def _market_snapshot(card, receipt):
    observations = card.get("card_context") or {}
    quote = (observations.get("quote") or {}).get("values") or {}
    mark = (observations.get("mark") or {}).get("values") or {}
    return MarketSnapshotV1(
        source_published_utc=utc_timestamp(receipt["source_published_venue_ms"]),
        bar_cutoff_utc=utc_timestamp(receipt["bar_cutoff_venue_ms"]),
        bid_price=quote.get("bidPrice"), ask_price=quote.get("askPrice"), mark_price=mark.get("markPrice"),
    )


def require_event_card_binding(event: CandidateEventV1, card, response) -> None:
    """Verify the exact Card A identity and snapshots before composing an advisory."""
    if type(card) is not dict:
        raise ValueError("EVENT_CARD_BINDING")
    radar = _bound_snapshot(card, response)
    if radar is None or radar != event.radar:
        raise ValueError("EVENT_RADAR_BINDING")
    receipt = card["evaluation_receipt"]
    if (card["card_id"] != event.source_card_id or card["symbol"] != event.symbol
            or card["market_status"] != event.market_status or card["evidence"] != event.source_lane
            or card["strategy"] != event.strategy or card.get("episode_id") != event.episode_id
            or card["evaluated_ms"] != utc_milliseconds(event.evaluated_utc)
            or receipt["source_publication_sha256"] != event.source_publication_sha256
            or _market_snapshot(card, receipt) != event.market
            or completed_end("5m", receipt["bar_cutoff_venue_ms"]) != utc_milliseconds(event.tick_utc)):
        raise ValueError("EVENT_CARD_BINDING")


def classify_candidate_events(card, context, *, tick_ms: int, previous=None) -> tuple[CandidateEventV1, ...]:
    """Return exact-status setup events or material changes in qualified Radar features."""
    radar = _bound_snapshot(card, context)
    if radar is None:
        return ()
    receipt = card["evaluation_receipt"]
    if completed_end("5m", receipt["bar_cutoff_venue_ms"]) != tick_ms:
        raise ValueError("CANDIDATE_TICK_BINDING")
    tick = utc_timestamp(tick_ms)
    status = card["market_status"]
    symbol, strategy = card["symbol"], card["strategy"]
    publication = receipt["source_publication_sha256"]
    episode_id = card.get("episode_id")
    market = _market_snapshot(card, receipt)
    events = []

    def emit(kind, identity, previous_signal=None):
        cooldown_key = digest([CANDIDATE_SCHEMA, symbol, strategy, kind, identity])
        events.append(CandidateEventV1(
            schema=CANDIDATE_SCHEMA,
            event_id=digest([cooldown_key, tick, card["card_id"], publication]),
            symbol=symbol,
            tick_utc=tick,
            event_type=kind,
            source_card_id=card["card_id"],
            source_publication_sha256=publication,
            source_lane=card["evidence"],
            evaluated_utc=utc_timestamp(card["evaluated_ms"]),
            strategy=strategy,
            episode_id=episode_id,
            market_status=status,
            cooldown_key=cooldown_key,
            previous_signal=previous_signal,
            market=market,
            radar=radar,
        ))

    if status in ("WATCH", "EXECUTABLE") and episode_id:
        emit(status, (episode_id,))
    if previous is not None:
        old_card, old_context = previous
        prior = _bound_snapshot(old_card, old_context)
        if (prior is not None and old_card["symbol"] == symbol and old_card.get("strategy") == strategy
                and old_card["evidence"] == card["evidence"]
                and 0 < card["evaluated_ms"] - old_card["evaluated_ms"] <= MAX_COMPARISON_AGE_MS):
            if prior.regime is not None and radar.regime is not None and prior.regime != radar.regime:
                emit("REGIME_SHIFT", (prior.regime, radar.regime), prior.regime)
            if (prior.liquidity_sweep is not None and radar.liquidity_sweep in ("LONG", "SHORT")
                    and prior.liquidity_sweep != radar.liquidity_sweep and prior.flow_end_utc < radar.flow_end_utc):
                emit("LIQUIDITY_SHIFT", (prior.liquidity_sweep, radar.liquidity_sweep), prior.liquidity_sweep)
    return tuple(events)


def scan_candidate_events(state_dir, cards, previous, *, tick_ms: int, symbols=SYMBOLS):
    """Read exact sidecars for current and preceding genuine cards before classification."""
    prior_by_symbol = {card["symbol"]: card for card in previous}
    events = []
    for card in cards:
        if card.get("evidence") != GENUINE or card.get("strategy_evaluated") is not True:
            continue
        context = read_card_context(state_dir, card, card_lane="GENUINE", symbols=symbols)
        old = prior_by_symbol.get(card["symbol"])
        prior = None
        if old is not None:
            prior = (old, read_card_context(state_dir, old, card_lane="GENUINE", symbols=symbols))
        events.extend(classify_candidate_events(card, context, tick_ms=tick_ms, previous=prior))
    return tuple(events)


def _fresh_scan_card(card, now_ms, *, symbols=SYMBOLS):
    receipt = card.get("evaluation_receipt") or {}
    visible = receipt.get("source_published_venue_ms")
    cutoff = receipt.get("bar_cutoff_venue_ms")
    stamp = card.get("evaluated_ms")
    return (
        card.get("symbol") in symbols
        and card.get("evidence") == receipt.get("source_lane") == GENUINE
        and receipt.get("source_origin") == ORIGIN_GENUINE
        and type(cutoff) is int and type(visible) is int and type(stamp) is int
        and 0 < cutoff <= visible <= stamp <= now_ms and now_ms - visible <= SCAN_PLAN_MAX_AGE_MS
        and type(receipt.get("source_scan_id")) is int
        and isinstance(receipt.get("source_publication_sha256"), str)
        and _DIGEST_RE.fullmatch(receipt["source_publication_sha256"])
        and card.get("market_status") in {"EXECUTABLE", "WATCH", "NO_SETUP", "INVALID"}
        and card.get("strategy_evaluated") is True
    )


def _scan_entry(card):
    plan = card.get("plan") or {}
    return [plan.get("entry_low"), plan.get("entry_high")]


def _scan_regime(card, context):
    block = (context.get("features") or {}).get("regime") or {}
    values = block.get("values") or {}
    if block.get("status") == "OK":
        return values.get("regime_1d_4h")
    return (card.get("current_regime_4h") or {}).get("direction")


def _decision_entry(card):
    try:
        low, high = (Decimal(value) for value in _scan_entry(card))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not low.is_finite() or not high.is_finite() or not 0 < low <= high:
        return None
    return tuple(text.rstrip("0").rstrip(".") if "." in text else text
                 for text in (format(low, "f"), format(high, "f")))


def _decision_regime(card):
    return (card.get("current_regime_4h") or {}).get("direction")


def _decision_blockers(card):
    if card["market_status"] != "WATCH":
        return ()
    return tuple(sorted(set(card.get("reasons") or ()) - ROUTINE_WATCH))


def _transition_ordinal(history, extract, before, after):
    count = 1
    prior = None
    for old in history:
        value = extract(old)
        if value is None:
            continue
        if prior != value and (prior, value) == (before, after):
            count += 1
        prior = value
    return count


def _transition_events(card, history):
    episode = card.get("episode_id")
    status = card["market_status"]
    if not episode or status == "NO_SETUP":
        return []
    strategy = card.get("strategy")
    prior = history[-1] if history else {}
    events = []

    def emit(code, meaning, important, ordinal=1):
        events.append({
            "id": digest([TRANSITION_POLICY, card["symbol"], strategy, episode, code, meaning, ordinal]),
            "code": code, "symbol": card["symbol"], "episode_id": episode, "important": important,
        })

    first_watch = status == "WATCH" and not any(old["market_status"] == "WATCH" for old in history)
    first_exec = status == "EXECUTABLE" and not any(old["market_status"] == "EXECUTABLE" for old in history)
    if first_watch:
        emit("NEW_WATCH", (), False)
    if first_exec:
        emit("FIRST_EXECUTABLE", (), True)
    reasons = set(card.get("reasons") or ())
    if (status == "INVALID" and prior.get("market_status") in {"WATCH", "EXECUTABLE"}
            and reasons & MATERIAL_INVALIDATIONS):
        emit("INVALIDATION", sorted(reasons & MATERIAL_INVALIDATIONS), True)
    if prior and status in {"WATCH", "EXECUTABLE"}:
        for code, extract, important in (
            ("BLOCKER_CHANGE", _decision_blockers, card.get("episode_state") in {"TRIGGERED", "EXECUTABLE"}),
            ("ENTRY_ZONE_CHANGE", _decision_entry, True),
            ("REGIME_CHANGE", _decision_regime, status == "EXECUTABLE"),
        ):
            before, after = extract(prior), extract(card)
            if before is not None and after is not None and before != after:
                emit(code, (before, after), important, _transition_ordinal(history, extract, before, after))
    return events


def _summary_id(tick_ms, symbol=None):
    return digest([TRANSITION_POLICY, "FOUR_HOUR_SUMMARY", tick_ms, symbol])


def delivery_selection(plan, cards, *, field_id=None, include_summary=True, aggregate_summary=False):
    """Coalesce one exact-card delivery per symbol, preserving semantic event IDs."""
    by_symbol = {}
    for event in plan["events"]:
        if "symbol" in event:
            by_symbol.setdefault(event["symbol"], []).append(event)
    summary = (
        include_summary
        and not aggregate_summary
        and any(event["code"] == "FOUR_HOUR_SUMMARY" for event in plan["events"])
    )
    facts = {fact["card_id"] for fact in plan["facts"]}
    selected = []
    for card in cards:
        if card["card_id"] not in facts:
            continue
        symbol = card["symbol"]
        events = list(by_symbol.get(symbol, ()))
        if summary and (card["market_status"] != "INVALID" or events):
            events.append({"id": _summary_id(plan["tick_ms"], symbol), "code": "FOUR_HOUR_SUMMARY", "important": False})
        if field_id is not None and card["market_status"] == "NO_SETUP":
            events.append({"id": digest([TRANSITION_POLICY, "FIELD_DEMONSTRATION", field_id, symbol]),
                           "code": "FIELD_DEMONSTRATION", "important": False})
        if events:
            selected.append((card, events))
    return sorted(selected, key=lambda item: (not any(event["important"] for event in item[1]), item[0]["symbol"]))


def plan_scan(root, *, previous, cards, tick_ms, summary, now_ms, symbols=SYMBOLS):
    """Plan one semantic batch for one scan. Missing observations remain explicit."""
    if type(tick_ms) is not int or tick_ms <= 0 or tick_ms % 300_000 or summary != (tick_ms % SUMMARY_MS == 0):
        raise ValueError("ANALYSIS_TICK_BINDING")
    if type(now_ms) is not int or not tick_ms <= now_ms <= tick_ms + SCAN_PLAN_MAX_AGE_MS:
        raise ValueError("ANALYSIS_SCAN_STALE")
    if isinstance(symbols, (str, bytes)):
        raise ValueError("ANALYSIS_SYMBOLS_INVALID")  # noqa: TRY004 - stable validation error
    universe = tuple(symbols)
    if (not universe or len(set(universe)) != len(universe)
            or any(type(sym) is not str or sym not in DAILY_USE_SYMBOLS for sym in universe)):
        raise ValueError("ANALYSIS_SYMBOLS_INVALID")
    by_episode = {}
    for card in previous:
        if (card.get("episode_id") and card.get("strategy_evaluated") is True and card.get("evidence") == GENUINE
                and card.get("market_status") in {"WATCH", "EXECUTABLE", "INVALID"}):
            by_episode.setdefault((card["symbol"], card["episode_id"], card.get("strategy")), []).append(card)
    facts, events = [], []
    scans = set()
    for card in cards:
        if not _fresh_scan_card(card, now_ms, symbols=universe) or card["evaluation_receipt"]["bar_cutoff_venue_ms"] < tick_ms:
            continue
        symbol = card["symbol"]
        resolved = read_card_context(root, card, card_lane="GENUINE", symbols=universe)
        context = resolved["context"] or {}
        card_events = _transition_events(card, by_episode.get((symbol, card.get("episode_id"), card.get("strategy")), ()))
        receipt = card["evaluation_receipt"]
        scans.add((receipt["source_scan_id"], receipt["source_publication_sha256"]))
        quote = (card.get("card_context") or {}).get("quote") or {}
        features = context.get("features") or {}
        facts.append({
            "symbol": symbol, "card_id": card["card_id"], "card_sha": digest(card), "episode_id": card.get("episode_id"),
            "state": card["market_status"], "blockers": card.get("reasons") or [],
            "as_of_ms": receipt["source_published_venue_ms"], "cutoff_ms": receipt["bar_cutoff_venue_ms"],
            "publication_sha": receipt["source_publication_sha256"],
            "context_sha": digest(context) if context else None, "source_sha": context.get("source_sha"),
            "context_status": context.get("context_status", resolved["reason"]),
            "generation": context.get("generation"),
            "quote": {k: quote.get("values", {}).get(k) for k in ("bidPrice", "askPrice")},
            "entry_zone": _scan_entry(card), "market_regime": _scan_regime(card, context),
            "missing_features": {key: value["reason"] or value["status"] for key, value in features.items()
                                 if value["status"] != "OK"} if features else {"all": resolved["reason"]},
            "account": "UNAVAILABLE",
        })
        events.extend(card_events)
    if len(scans) > 1 or len({item["symbol"] for item in facts}) != len(facts):
        raise ValueError("ANALYSIS_MIXED_SCAN")
    if summary and facts:
        events.append({"id": _summary_id(tick_ms), "code": "FOUR_HOUR_SUMMARY", "important": False})
    return {"tick_ms": tick_ms, "facts": facts, "events": events,
            "missing_symbols": sorted(set(universe) - {item["symbol"] for item in facts}) if summary else []}
