"""Classify bound deterministic market cards and Radar V2 observations."""

from quant_core.collector import GENUINE, ORIGIN_FIXTURE, ORIGIN_GENUINE, ORIGIN_LOOPBACK, QA, completed_end
from quant_core.model import CARD, digest
from quant_core.monitoring_contracts import (
    CANDIDATE_SCHEMA, MARKET_STATUSES, CandidateEventV1, MarketSnapshotV1, RadarSnapshotV1, utc_milliseconds, utc_timestamp,
)
from quant_transport.routes import SYMBOLS, is_symbol

from .context_reader import canonical_sha256, read_card_context, validate_query_response

MAX_COMPARISON_AGE_MS = 30 * 60_000
CARD_LANES = {ORIGIN_GENUINE: ("GENUINE", GENUINE),
              ORIGIN_FIXTURE: ("SYNTHETIC", QA), ORIGIN_LOOPBACK: ("SYNTHETIC", QA)}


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
