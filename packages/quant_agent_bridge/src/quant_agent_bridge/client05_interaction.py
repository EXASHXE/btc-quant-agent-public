"""CLIENT-05 action bindings and pending results on the authenticated Feishu route."""

import hmac
import json
from dataclasses import dataclass, field
from threading import BoundedSemaphore, Thread
from time import monotonic

from quant_core.admission import CausalAdapter
from quant_core.model import digest
from quant_core.monitoring_contracts import LockedAccountContextProvider, utc_milliseconds
from quant_core.radar_runtime import radar_state_path
from quant_core.review_storage import review_db
from quant_transport.routes import DAILY_USE_SYMBOLS

from . import market_summary_view
from .candidate_events import classify_candidate_events
from .client05_cards import (
    SKIP_REASONS,
    render_inspection,
    render_opportunity,
    render_overview,
    render_skip_confirmation,
    render_unavailable_inspection,
)
from .event_advisory import (
    BackendReply,
    advisory_prompt_v2,
    build_authoritative_numbers,
    estimate_tokens,
    is_watch_advisory_eligible_assessment,
    route_advisory_tier,
    valid_provider_usage,
    validate_event_advisory_v2,
    verify_advisory_v2,
)
from .event_llm_gate import _assessment_identity_bound, _bound_assessment
from .facade import BridgeError, card_evidence, positive_timestamp
from .feishu_card import review_action_id
from .market_review import market_review_request, verify_market_review
from .market_summary_view import (
    SUMMARY_CADENCE_MS,
    SUMMARY_MAX_AGE_MS,
    ClosedPriceHistory,
    build_market_summary_view,
    extract_causal_4h_change_from_bars,
    project_closed_price_history,
)
from .outbox import CARD_UPDATES_NAME, CardUpdateOutbox
from .review_privacy import stable_id
from .unified_opportunity_view import build_unified_opportunity_view

CARD_FORMAT = "CLIENT05_SOL_V52"
ACTIONS = {
    "overview": {"select", "inspect", "refresh", "market_ai"},
    "inspection": {"refresh", "inspection_ai"},
    "candidate": {"track", "skip_menu", "skip", "candidate", "fast", "deep", "refresh"},
}
_AI_ACTIONS = {"market_ai", "inspection_ai", "fast", "deep"}
_APP_ID = 0x51433541
_SCHEMA = (
    """CREATE TABLE reviews (
        request_id TEXT PRIMARY KEY, started_ms INTEGER NOT NULL, until_ms INTEGER NOT NULL,
        state TEXT NOT NULL, result TEXT
    ) WITHOUT ROWID""",
    "CREATE INDEX reviews_time ON reviews(started_ms)",
)
DAY_MS = 86_400_000


@dataclass(frozen=True, slots=True)
class CapturedMarket:
    view: object
    cards: dict
    contexts: dict
    history_by_symbol: dict[str, ClosedPriceHistory] = field(default_factory=dict)


def capture_latest(interaction):
    """Reopen the most recent local publication without issuing a market request."""
    candidates = [card for card in interaction.facade.latest_cards()
                  if card.get("symbol") in DAILY_USE_SYMBOLS
                  and isinstance(card.get("evaluation_receipt"), dict)
                  and positive_timestamp(card["evaluation_receipt"].get("source_published_venue_ms"))]
    if not candidates:
        raise BridgeError("CLIENT05_NO_CAPTURE")
    source = max(candidates, key=lambda c: (c["evaluation_receipt"]["source_published_venue_ms"],
                                            c["evaluation_receipt"].get("source_scan_id", 0)))
    receipt = source["evaluation_receipt"]
    rows = {
        card["symbol"]: card for card in candidates
        if all(card["evaluation_receipt"].get(key) == receipt.get(key)
               for key in ("source_publication_sha256", "source_scan_id", "bar_cutoff_venue_ms"))
    }
    contexts = {}
    changes = {}
    histories = {}
    for symbol, card in rows.items():
        try:
            contexts[symbol] = interaction.market_context(card_id=card["card_id"])
        except (ValueError, OSError):
            continue
    cutoff = receipt.get("bar_cutoff_venue_ms")
    if not positive_timestamp(cutoff):
        raise BridgeError("CLIENT05_NO_CAPTURE")
    evidence = radar_state_path(interaction.facade.state) / "market_evidence.sqlite"
    if evidence.is_file():
        adapter = CausalAdapter(evidence)
        for symbol, card in rows.items():
            try:
                market = adapter.read(symbol, scan=receipt["source_scan_id"])
                if (market.source.get("source_publication_sha256") == receipt["source_publication_sha256"]
                        and market.cutoff_ms == cutoff):
                    bars = market.bars.get("4h", ())
                    published = card["evaluation_receipt"]["source_published_venue_ms"]
                    change = extract_causal_4h_change_from_bars(
                        bars, bar_cutoff_ms=cutoff, as_of_ms=published,
                        source_publication_sha256=receipt["source_publication_sha256"],
                    )
                    if change is not None:
                        changes[symbol] = change
                    if market.evaluated_ms == published:
                        history = project_closed_price_history(bars, cutoff_ms=cutoff, published_ms=published)
                        if history is not None:
                            histories[symbol] = history
            except (ValueError, OSError):
                continue
    tick = cutoff - cutoff % SUMMARY_CADENCE_MS
    view = build_market_summary_view(
        configured_symbols=DAILY_USE_SYMBOLS, tick_ms=tick, now_ms=max(c["evaluated_ms"] for c in rows.values()),
        cards=list(rows.values()), contexts_by_symbol=contexts, causal_4h_change_by_symbol=changes,
        latest_in_window=True,
    )
    return CapturedMarket(view, rows, contexts, histories)


def overview_binding(view):
    return digest([
        view.source_publication_sha256, view.source_scan_id, view.tick_ms,
        [(row.symbol, row.card_id, row.disposition) for row in view.rows],
    ])


def bind_actions(surface, snapshot, *, chat_id, sender_open_id, signing_key, symbol=None, revision=1):
    def bind(action, **extra):
        value = {"card_format": CARD_FORMAT, "surface": surface, "snapshot": snapshot,
                 "revision": revision, "action": action, **extra}
        if symbol is not None:
            value["symbol"] = symbol
        return value | {"action_id": review_action_id(
            value, chat_id=chat_id, sender_open_id=sender_open_id, signing_key=signing_key,
        )}
    return bind


class Client05Interaction:
    def __init__(self, interaction, *, clock_ms, policy, ledger, candidate_backend=None, market_backend=None,
                 authorized=lambda: False, capture=None):
        self.interaction = interaction
        self.clock_ms = clock_ms
        self.policy = policy
        self.ledger = ledger
        self.candidate_backend = candidate_backend
        self.market_backend = market_backend
        self.authorized = authorized
        self.capture = capture or (lambda: capture_latest(interaction))
        self.slot = BoundedSemaphore()

    def handle(self, origin, value, *, signing_key, option=None):
        # GatewayIngress has already authenticated the relay and paired the
        # recipient. The action binds the resource and its revision to that pair.
        fields = {"action_id", "card_format", "surface", "snapshot", "revision", "action"}
        if (type(value) is not dict or not fields <= value.keys() <= fields | {"symbol", "reason"}
                or value["card_format"] != CARD_FORMAT or type(value["surface"]) is not str
                or value["surface"] not in ACTIONS or type(value["action"]) is not str
                or value["action"] not in ACTIONS[value["surface"]]
                or type(value["revision"]) is not int or value["revision"] < 1):
            raise BridgeError("CLIENT05_ACTION_INVALID")
        snapshot = stable_id(value["snapshot"], hashed=True)
        action_id = stable_id(value["action_id"], hashed=True)
        surface, action = value["surface"], value["action"]
        symbol = value.get("symbol")
        supported = DAILY_USE_SYMBOLS if surface == "candidate" else market_summary_view.SUPPORTED_SUMMARY_SYMBOLS
        if (symbol is not None and (type(symbol) is not str or symbol not in supported)
                or (action == "skip") != ("reason" in value)
                or (action == "skip" and (type(value["reason"]) is not str or value["reason"] not in SKIP_REASONS))
                or (action == "select" and (type(option) is not str or option not in supported))):
            raise BridgeError("CLIENT05_ACTION_ARGUMENT")
        expected = review_action_id(
            {k: v for k, v in value.items() if k != "action_id"}, chat_id=origin.chat_id,
            sender_open_id=origin.sender_open_id, signing_key=signing_key,
        )
        if not hmac.compare_digest(action_id, expected):
            raise BridgeError("CLIENT05_ACTION_AUDIENCE")

        def binder(kind, key, *, selected=None, revision=1):
            return bind_actions(kind, key, chat_id=origin.chat_id, sender_open_id=origin.sender_open_id,
                                signing_key=signing_key, symbol=selected, revision=revision)

        if surface != "candidate" and value["revision"] != 1:
            raise BridgeError("CLIENT05_ACTION_ARGUMENT")
        if surface == "candidate":
            rendered = self._candidate(origin, value, binder)
        else:
            rendered = self._market(origin, surface, action, snapshot, option if action == "select" else symbol,
                                    binder)
        return {"card": {"type": "raw", "data": rendered}}

    def _market(self, origin, surface, action, snapshot, symbol, binder):
        captured = self.capture()
        view = captured.view
        selected = symbol if symbol in view.configured_symbols else view.configured_symbols[0]
        now = self.clock_ms()
        historical = view.as_of_ms is None or now - view.as_of_ms > SUMMARY_MAX_AGE_MS
        state = "UNAVAILABLE" if self.market_backend is None or not self.policy.enabled else "UNKNOWN"
        notice = "历史快照 · 尚无更新发布" if historical else None
        if surface == "overview" and action != "inspect":
            revision = overview_binding(view)
            if revision != snapshot:
                notice = "已切换至最新发布" if not historical else notice
                state = "POLICY_SKIP" if action in _AI_ACTIONS else state
            elif action == "refresh" and not historical:
                notice = "已核对最新发布"
            review = None
            if action == "market_ai" and state != "POLICY_SKIP":
                facts = [
                    {"symbol": row.symbol, "status": row.disposition, "price": row.latest_price,
                     "change_4h": row.change_4h_pct, "structure": row.structure_label,
                     "funding": row.funding_rate, "reason": row.dominant_blocker}
                    for row in view.rows
                ]
                if historical or not any(row.latest_price is not None for row in view.rows):
                    state = "POLICY_SKIP"
                else:
                    state, review = self._market_job(origin, revision, surface, view.as_of_ms, facts)
            return render_overview(
                view, action=binder("overview", revision, selected=selected), selected=selected, ai_state=state,
                review=review, notice=notice,
            )

        row = next(row for row in view.rows if row.symbol == selected)
        card = captured.cards.get(selected)
        if card is None:
            # A blocked/missing row has no Card A. Build a display-only no-facts
            # input and retain the actual source disposition and reason.
            return render_unavailable_inspection(
                view, row, notice=notice,
                action=binder("inspection", digest([overview_binding(view), selected, row.disposition]), selected=selected),
            )
        context = captured.contexts.get(selected)
        projection, _ = self._projection(card, context)
        revision = card["card_id"]
        if surface == "inspection" and snapshot != revision and not historical:
            notice = "已切换至最新发布"
        elif action == "refresh" and not historical:
            notice = "已核对最新发布"
        review = None
        if action == "inspection_ai":
            if snapshot != revision or historical or not row.valid_fact or projection.market_status == "SOURCE_BLOCKED":
                state = "POLICY_SKIP"
            else:
                m = projection.market_state
                facts = [{"symbol": selected, "status": projection.market_status, "price": m.mark_price,
                          "structure": m.structure_label, "atr_4h": m.atr_4h, "funding": m.funding_rate,
                          "observed_oi_base": row.observed_oi_base, "observed_spread_usdt": row.observed_spread_usdt,
                          "reasons": list(projection.reasons)}]
                state, review = self._market_job(origin, revision, surface, view.as_of_ms, facts)
        return render_inspection(
            projection, card, action=binder("inspection", revision, selected=selected),
            summary_row=row, history=captured.history_by_symbol.get(selected) if row.valid_fact else None,
            notice=notice, ai_state=state, review=review,
        )

    def _candidate(self, origin, value, binder):
        card = self.interaction.facade.card_detail(value["snapshot"])
        symbol = card["symbol"]
        episode = card.get("episode") or {}
        episode_id = card.get("episode_id")
        if value.get("symbol") != symbol or not episode_id or episode_id != episode.get("episode_id"):
            raise BridgeError("CLIENT05_CANDIDATE_BINDING")
        latest = self.interaction.facade.latest_cards(symbol)
        updates_path = self.interaction.facade.state / CARD_UPDATES_NAME
        latest_status = (CardUpdateOutbox(self.interaction.facade.state).episode_latest_status(
            receive_id=origin.chat_id, episode_id=episode_id,
        ) if updates_path.exists() else None)
        now = self.clock_ms()
        current = (
            any(row["card_id"] == card["card_id"] for row in latest)
            and (latest_status is None or (not latest_status["is_terminal"]
                                           and value["revision"] == latest_status["current_revision"]))
            and not card.get("historical_demo") and not episode.get("historical_demo")
        )
        try:
            context = self.interaction.market_context(card_id=card["card_id"])
        except (ValueError, OSError):
            context = None
        view, context = self._projection(card, context, now_ms=now, revision=value["revision"])
        action = value["action"]
        buttons = binder("candidate", card["card_id"], selected=symbol, revision=value["revision"])
        if not current or view.is_terminal:
            return render_opportunity(view, card, notice="历史快照 · 机会已更新或失效")
        if card_evidence(card) != "GENUINE":
            raise BridgeError("CLIENT05_SYNTHETIC_WRITE_FORBIDDEN")
        if (not view.allow_state_writing_actions or not card["evaluated_ms"] <= origin.time_ms < view.expires_at_ms
                or (latest_status is None and value["revision"] != 1)):
            raise BridgeError("CLIENT05_CANDIDATE_BINDING")
        if action == "skip_menu":
            return render_skip_confirmation(buttons)
        assessment, advisory, public = self.interaction.watchlist.details(card)
        event = self._event(card, context)
        state = None
        if action in ("track", "skip"):
            request = {"action": action, "episode_id": episode_id}
            if action == "skip":
                request["note"] = SKIP_REASONS[value["reason"]]
            self.interaction._handle(origin, request, request_id=value["action_id"], bound_card=card)
            notice = "已关注" if action == "track" else "已跳过 · " + request["note"]
        else:
            notice = None
        eligibility = self._candidate_eligibility(event, card, assessment, now)
        if not self.policy.enabled:
            eligibility = "UNAVAILABLE"
        if action in ("fast", "deep"):
            state, result = self._candidate_job(value["action_id"], action, event, card, context, assessment)
            if state == "POLICY_SKIP" and eligibility == "UNAVAILABLE":
                state = "UNAVAILABLE"
            advisory = validate_event_advisory_v2(result) if state == "COMPLETE" else None
            public = state == "COMPLETE"
        if public and advisory is not None and event is not None and advisory.verification_status == "VERIFIED":
            view = build_unified_opportunity_view(
                card, market_context=context, event=event, advisory=advisory, now_ms=now,
                revision=value["revision"], stale_advisory_policy="FALLBACK",
            )
            if view.advisory.state != "VERIFIED" and state == "COMPLETE":
                state = "STALE"
        else:
            state = "FAILED" if state == "COMPLETE" else state
        watch_eligibility = None
        if event is not None and event.market_status == "WATCH":
            bound = _assessment_identity_bound(assessment, event)
            if bound is not None:
                watch_eligibility = ("AVAILABLE" if is_watch_advisory_eligible_assessment(
                    bound, event=event, card=card,
                ) else "INELIGIBLE")
        return render_opportunity(view, card, action=buttons, ai_state=state, notice=notice,
                                  pending_action=action if state == "PENDING" else None,
                                  manual_eligibility=eligibility, watch_eligibility=watch_eligibility)

    @staticmethod
    def _projection(card, context, **options):
        try:
            return build_unified_opportunity_view(card, market_context=context, **options), context
        except BridgeError as error:
            if error.code != "CONTEXT_INVALID":
                raise
            return build_unified_opportunity_view(card, **options), None

    @staticmethod
    def _event(card, context):
        receipt = card.get("evaluation_receipt") or {}
        cutoff = receipt.get("bar_cutoff_venue_ms")
        if context is None or not positive_timestamp(cutoff):
            return None
        return next(iter(classify_candidate_events(card, context, tick_ms=cutoff - cutoff % 300_000)), None)

    def _market_job(self, origin, snapshot, surface, as_of, facts):
        if self.market_backend is None:
            return "UNAVAILABLE", None
        request = market_review_request(snapshot, scope=surface, as_of_ms=as_of, facts=facts)
        tier = "FAST" if surface == "overview" else "STRONG"
        model = self.policy.model_for_tier(tier)
        request_key = digest([request.request_id, origin.chat_id, origin.sender_open_id])
        state, result = self._job(
            request_key, request.prompt, model, self.market_backend,
            lambda reply: verify_market_review(reply, request, model=model, maximum=self.policy.max_output_tokens),
        )
        return state, (result["thesis"], result["limitation"]) if result else None

    def _candidate_eligibility(self, event, card, assessment, now):
        if self.candidate_backend is None:
            return "UNAVAILABLE"
        if event is None:
            return "NO_EVENT"
        if (not _bound_assessment(assessment, event, card=card)
                or now >= utc_milliseconds(event.tick_utc) + self.policy.max_event_age_seconds * 1000):
            return "INELIGIBLE"
        routed_tier, _ = route_advisory_tier(event, card=card, assessment=assessment, now_ms=now)
        return "INELIGIBLE" if routed_tier == "ZERO" else "AVAILABLE"

    def _candidate_job(self, action_id, action, event, card, context, assessment):
        if event is None:
            return "NO_EVENT", None
        eligibility = self._candidate_eligibility(event, card, assessment, self.clock_ms())
        tier = "FAST" if action == "fast" else "STRONG"
        if eligibility != "AVAILABLE" or (event.market_status == "WATCH" and tier != "FAST"):
            return "POLICY_SKIP", None
        model = self.policy.model_for_tier(tier)
        account = LockedAccountContextProvider().read()
        prompt = advisory_prompt_v2(event, account, tier=tier, card=card, market_context=context, public_only=True)
        numbers = build_authoritative_numbers(event, card=card, market_context=context)

        def verify(reply):
            stamp = self.clock_ms()
            if stamp >= min(card["episode"]["expires_at_ms"],
                            utc_milliseconds(event.tick_utc) + self.policy.max_event_age_seconds * 1000):
                raise ValueError("EVENT_STALE")
            return verify_advisory_v2(
                reply, event, account, tier=tier, authoritative_numbers=numbers,
                model_requested=model, now_ms=stamp, max_output_tokens=self.policy.max_output_tokens,
                require_evidence_refs=True,
            ).to_json_object()

        return self._job(action_id, prompt, model, self.candidate_backend.generate, verify)

    def _job(self, action_id, prompt, model, backend, verify):
        now = self.clock_ms()
        if (not self.policy.enabled or self.authorized() is not True
                or estimate_tokens(prompt) > self.policy.max_input_tokens):
            return "POLICY_SKIP", None
        with review_db(self.ledger, _APP_ID, schema=_SCHEMA) as db:
            row = db.execute("SELECT * FROM reviews WHERE request_id=?", (action_id,)).fetchone()
            if row:
                if row["state"] == "PENDING" and now >= row["until_ms"]:
                    db.execute("UPDATE reviews SET state='FAILED' WHERE request_id=?", (action_id,))
                    return "FAILED", None
                return row["state"], json.loads(row["result"]) if row["result"] is not None else None
            today = now - now % DAY_MS
            db.execute("DELETE FROM reviews WHERE started_ms<?", (today - DAY_MS,))
            calls = db.execute("SELECT COUNT(*) FROM reviews WHERE started_ms>=?", (today,)).fetchone()[0]
            if calls >= self.policy.daily_call_cap or not self.slot.acquire(blocking=False):
                return "POLICY_SKIP", None
            try:
                db.execute("INSERT INTO reviews VALUES (?, ?, ?, 'PENDING', NULL)",
                           (action_id, now, now + self.policy.timeout_ms + 1000))
            except BaseException:
                self.slot.release()
                raise

        def work():
            state, result = "FAILED", None
            try:
                if self.authorized() is True:
                    deadline = monotonic() + self.policy.timeout_ms / 1000
                    reply = backend(
                        prompt, model_requested=model, max_input_tokens=self.policy.max_input_tokens,
                        max_output_tokens=self.policy.max_output_tokens, timeout_ms=self.policy.timeout_ms,
                    )
                    if (type(reply) is BackendReply and monotonic() < deadline and self.authorized() is True
                            and valid_provider_usage(reply)
                            and (reply.input_tokens is None or reply.input_tokens <= self.policy.max_input_tokens)):
                        result = verify(reply)
                        state = "COMPLETE"
            except Exception:  # noqa: BLE001
                # Provider exceptions may carry sensitive wire contents.
                result = None
            finally:
                try:
                    with review_db(self.ledger, _APP_ID, schema=_SCHEMA) as db:
                        db.execute("UPDATE reviews SET state=?, result=? WHERE request_id=? AND state='PENDING'",
                                   (state, json.dumps(result, ensure_ascii=False) if result is not None else None, action_id))
                finally:
                    self.slot.release()

        try:
            Thread(target=work, name="quant-client05-review", daemon=True).start()
        except RuntimeError:
            self.slot.release()
            with review_db(self.ledger, _APP_ID, schema=_SCHEMA) as db:
                db.execute("UPDATE reviews SET state='FAILED' WHERE request_id=?", (action_id,))
            return "FAILED", None
        return "PENDING", None
