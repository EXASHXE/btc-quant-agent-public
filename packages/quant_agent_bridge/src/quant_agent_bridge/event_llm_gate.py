"""Opt-in event dispatch with durable quota and fail-closed dry-run rendering."""

from dataclasses import dataclass, fields
from queue import Empty, Queue
import sqlite3
from threading import Lock, Thread
import time
from typing import Literal

from quant_core.event_bus import MAX_COOLDOWN_SECONDS, MAX_DAILY_CALLS, EventBus, advisory_outcome_fields
from quant_core.monitoring_contracts import AccountContextV1, LockedAccountContextProvider, utc_milliseconds
from quant_core.position_guardian import DELIVERY_LABEL_NO_LLM, GuardianAlertV1

from .event_advisory import (
    DELIVERY_LABEL_FALLBACK, DELIVERY_LABEL_VERIFIED, FIXTURE_MODEL, AdvisoryBackend, advisory_prompt,
    advisory_prompt_v2, build_authoritative_numbers, fallback_advisory_v2, rejected_advisory, route_advisory_tier,
    valid_model, verify_advisory, verify_advisory_v2,
)
from .feishu_card import (
    render_event_advisory, render_event_advisory_v2, render_event_cards, render_event_cards_v2,
    render_guardian_alert_card,
)
from .opportunity_watchlist import WATCHLIST_DB, OpportunityWatchlist

MAX_FRESH_ACCOUNT_MS = 300_000


@dataclass(frozen=True, slots=True)
class EventAdvisoryPolicy:
    enabled: bool = False
    symbol_cooldown_seconds: int = 900
    daily_call_cap: int = 12
    max_event_age_seconds: int = 300
    max_input_tokens: int = 4096
    max_output_tokens: int = 512
    timeout_ms: int = 5000
    max_events_per_cycle: int = 3
    model_requested: str = FIXTURE_MODEL
    advisory_version: Literal["v1", "v2"] = "v1"
    fast_model_requested: str | None = None
    strong_model_requested: str | None = None

    def __post_init__(self):
        bounds = (
            (self.symbol_cooldown_seconds, 0, MAX_COOLDOWN_SECONDS),
            (self.daily_call_cap, 1, MAX_DAILY_CALLS),
            (self.max_event_age_seconds, 30, 900),
            (self.max_input_tokens, 128, 32_768),
            (self.max_output_tokens, 128, 4096),
            (self.timeout_ms, 1, 10_000),
            (self.max_events_per_cycle, 1, 5),
        )
        if (type(self.enabled) is not bool or not valid_model(self.model_requested)
                or self.advisory_version not in ("v1", "v2")
                or (self.fast_model_requested is not None and not valid_model(self.fast_model_requested))
                or (self.strong_model_requested is not None and not valid_model(self.strong_model_requested))
                or any(type(value) is not int or not lower <= value <= upper
                       for value, lower, upper in bounds)):
            raise ValueError("INVALID_EVENT_ADVISORY_POLICY")

    @classmethod
    def parse(cls, obj):
        if type(obj) is not dict or obj.keys() - {field.name for field in fields(cls)}:
            raise ValueError("INVALID_EVENT_ADVISORY_POLICY_FIELDS")
        return cls(**obj)

    def model_for_tier(self, tier: str) -> str:
        if tier == "STRONG" and self.strong_model_requested is not None:
            return self.strong_model_requested
        if tier == "FAST" and self.fast_model_requested is not None:
            return self.fast_model_requested
        return self.model_requested


class EventAdvisoryGate:
    def __init__(self, bus: EventBus, policy: EventAdvisoryPolicy, backend: AdvisoryBackend, *, account_provider=None):
        self.bus = bus
        self.policy = policy
        self.backend = backend
        self.account_provider = account_provider if account_provider is not None else LockedAccountContextProvider()
        # A backend that ignores its timeout can occupy one slot. Its late
        # output can never reach the verifier or the durable dispatch path.
        self._backend_slot = Lock()

    def _invoke(self, prompt, timeout_ms, *, model_requested=None):
        result = Queue(maxsize=1)
        requested = model_requested or self.policy.model_requested

        def generate():
            try:
                reply = self.backend.generate(
                    prompt, model_requested=requested, max_input_tokens=self.policy.max_input_tokens,
                    max_output_tokens=self.policy.max_output_tokens, timeout_ms=timeout_ms,
                )
                result.put(("RETURNED", reply))
            except TimeoutError:
                result.put(("BACKEND_TIMEOUT", None))
            except Exception:
                result.put(("BACKEND_ERROR", None))
            finally:
                self._backend_slot.release()

        deadline = time.monotonic() + timeout_ms / 1000
        try:
            Thread(target=generate, name="event-advisory-backend", daemon=True).start()
        except RuntimeError:
            self._backend_slot.release()
            return "BACKEND_ERROR", None
        try:
            response = result.get(timeout=max(0, deadline - time.monotonic()))
        except Empty:
            return "BACKEND_TIMEOUT", None
        return response if time.monotonic() < deadline else ("BACKEND_TIMEOUT", None)

    def run_one(self, *, clock_ms, load_card, authorized=lambda: True) -> dict | None:
        """Commit a terminal receipt before disclosing the dry-run card payload."""
        def approved():
            try:
                return authorized() is True
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                return False

        policy = self.policy
        if not policy.enabled or not approved():
            return None
        now = clock_ms()
        claim = self.bus.claim(now_ms=now, lease_ms=policy.timeout_ms + 5000)
        if claim is None:
            return None
        event = claim.event
        fresh_until = min(claim.deadline_ms, utc_milliseconds(event.tick_utc) + policy.max_event_age_seconds * 1000)

        def finish(status, reason, *, advisory=None, cards=None):
            stamp = clock_ms()
            if stamp >= fresh_until:
                status, reason, advisory, cards = "EXPIRED", "EVENT_STALE", None, None
            payload = advisory.to_json_object() if advisory is not None else None
            saved = self.bus.finish_claim(claim, status, reason, now_ms=stamp, advisory=payload)
            if not saved:
                return outcome("EXPIRED", "LEASE_LOST")
            return outcome(status, reason, payload=payload, cards=cards)

        def outcome(status, reason, *, payload=None, cards=None):
            result = {"event_id": event.event_id, "status": status, "reason": reason, **advisory_outcome_fields(payload)}
            if payload is not None:
                result["advisory"] = payload
            if cards is not None:
                result.update(cards)
            return result

        if now >= fresh_until:
            return finish("EXPIRED", "EVENT_STALE")
        if (utc_milliseconds(event.evaluated_utc) > now or event.market_status == "INVALID"
                or (event.market_status == "NO_SETUP" and event.event_type not in ("REGIME_SHIFT", "LIQUIDITY_SHIFT"))):
            return finish("REJECTED", "EVENT_SEVERITY_OR_CLOCK")

        try:
            card, context = load_card(event)
            cards = render_event_cards(card, context, event)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            return finish("REJECTED", "SOURCE_BINDING")
        try:
            account = self.account_provider.read()
            if type(account) is not AccountContextV1:
                raise ValueError("ACCOUNT_CONTEXT_REQUIRED")
            if account.as_of_utc is not None:
                age = now - utc_milliseconds(account.as_of_utc)
                if age < 0 or (account.status == "FRESH" and age > MAX_FRESH_ACCOUNT_MS):
                    raise ValueError("ACCOUNT_SNAPSHOT_CLOCK")
        except Exception:
            return finish("REJECTED", "ACCOUNT_CONTEXT_INVALID", cards=cards)

        prompt = advisory_prompt(event, account)
        if len(prompt) > policy.max_input_tokens:
            return finish("REJECTED", "INPUT_BUDGET", cards=cards)

        def fallback(reason, now_ms):
            return finish("REJECTED", reason, cards=cards, advisory=rejected_advisory(
                event, account, model_requested=policy.model_requested, now_ms=now_ms,
            ))

        if not approved():
            return finish("REJECTED", "AUTHORITY_CHANGED")
        now = clock_ms()
        if now >= fresh_until:
            return finish("EXPIRED", "EVENT_STALE")
        if not self._backend_slot.acquire(blocking=False):
            return fallback("BACKEND_BUSY", now)
        try:
            reservation = self.bus.reserve_invocation(claim, now_ms=now, daily_cap=policy.daily_call_cap,
                                                      cooldown_seconds=policy.symbol_cooldown_seconds)
            now = clock_ms()
        except BaseException:
            self._backend_slot.release()
            raise
        if reservation != "RESERVED" or now >= fresh_until:
            self._backend_slot.release()
            if reservation == "ALREADY_RESERVED":
                # An already charged claim cannot be completed by a second attempt.
                return outcome("PENDING", reservation)
            if now >= fresh_until or reservation == "LEASE_LOST":
                return finish("EXPIRED", "EVENT_STALE")
            return finish("REJECTED", reservation, cards=cards)

        invoked_ms = now
        state, reply = self._invoke(prompt, min(policy.timeout_ms, fresh_until - invoked_ms))
        now = clock_ms()
        if now < invoked_ms:
            return finish("REJECTED", "INVOCATION_CLOCK_REGRESSION")
        if now >= fresh_until:
            return finish("EXPIRED", "EVENT_STALE")
        if not approved():
            return finish("REJECTED", "AUTHORITY_CHANGED")
        if state != "RETURNED":
            return fallback(state, now)
        try:
            advisory = verify_advisory(reply, event, account, model_requested=policy.model_requested,
                                       now_ms=now, max_output_tokens=policy.max_output_tokens)
            cards["card_b"] = render_event_advisory(event, advisory)
        except ValueError:
            return fallback("VERIFIER_REJECTED", now)
        return finish("DISPATCHED", "DRY_RUN_VERIFIED", advisory=advisory, cards=cards)

    @staticmethod
    def emit_critical_alert(alert: GuardianAlertV1) -> dict:
        """Bypass LLM completely for critical deterministic Position Guardian / venue alerts."""
        if type(alert) is not GuardianAlertV1:
            raise ValueError("GUARDIAN_ALERT_REQUIRED")
        return {
            "alert_id": alert.alert_id,
            "symbol": alert.symbol,
            "alert_type": alert.alert_type,
            "severity": alert.severity,
            "status": "DISPATCHED",
            "reason": "CRITICAL_ALERT_LLM_BYPASSED",
            "routing_tier": "ZERO",
            "bypass_llm": True,
            "delivery_label": DELIVERY_LABEL_NO_LLM,
            "card_a_delivery_ready": True,
            "advisory_status": "NOT_GENERATED",
            "delivery_status": "READY_NO_LLM",
            "card_a": render_guardian_alert_card(alert),
            "card_b": None,
        }

    def run_one_v2(
        self,
        *,
        clock_ms,
        load_card,
        authorized=lambda: True,
        load_context=None,
        critical_alert: GuardianAlertV1 | None = None,
    ) -> dict | None:
        """Adaptive open-language EventAdvisoryV2 consumer with Owner fallback & critical-alert bypass.

        Owner Delivery Rule:
        - Critical deterministic alerts bypass LLM completely (`DETERMINISTIC_ALERT_NO_LLM`).
        - Ordinary proactive opportunities (`WATCH` / `EXECUTABLE`) still emit deterministic Card A
          explicitly labeled `LLM_UNAVAILABLE / DETERMINISTIC_FALLBACK` on any LLM failure, timeout,
          budget exhaustion, or verification rejection.
        """
        if critical_alert is not None:
            return self.emit_critical_alert(critical_alert)

        def approved():
            try:
                return authorized() is True
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                return False

        policy = self.policy
        if not policy.enabled or not approved():
            return None
        now = clock_ms()
        claim = self.bus.claim(now_ms=now, lease_ms=policy.timeout_ms + 5000)
        if claim is None:
            return None
        event = claim.event
        fresh_until = min(claim.deadline_ms, utc_milliseconds(event.tick_utc) + policy.max_event_age_seconds * 1000)

        def outcome(status, reason, *, payload=None, cards=None, tier=None, tier_reasons=(),
                    delivery_label=None, card_a_delivery_ready=False):
            result = {
                "event_id": event.event_id,
                "status": status,
                "reason": reason,
                **advisory_outcome_fields(payload),
                "card_a_delivery_ready": card_a_delivery_ready,
            }
            if tier is not None:
                result["routing_tier"] = tier
                result["routing_reasons"] = list(tier_reasons)
            if delivery_label is not None:
                result["delivery_label"] = delivery_label
            if payload is not None:
                result["advisory"] = payload
            if cards is not None:
                result["card_a"] = cards["card_a"]
                result["card_b"] = cards["card_b"]
            return result

        bound_card = assessment = None
        advisory_public = False

        def finish(status, reason, *, advisory=None, cards=None, tier=None, tier_reasons=(),
                   delivery_label=None, card_a_delivery_ready=False):
            stamp = clock_ms()
            if stamp >= fresh_until:
                status, reason, advisory, cards, delivery_label, card_a_delivery_ready = (
                    "EXPIRED", "EVENT_STALE", None, None, None, False
                )
            payload = advisory.to_json_object() if advisory is not None else None
            saved = self.bus.finish_claim(claim, status, reason, now_ms=stamp, advisory=payload)
            if not saved:
                return outcome("EXPIRED", "LEASE_LOST")
            result = outcome(
                status, reason, payload=payload, cards=cards, tier=tier, tier_reasons=tier_reasons,
                delivery_label=delivery_label, card_a_delivery_ready=card_a_delivery_ready,
            )
            if status != "EXPIRED" and bound_card is not None and (assessment is not None or advisory is not None):
                try:
                    OpportunityWatchlist(self.bus.path.with_name(WATCHLIST_DB)).retain_details(
                        bound_card, assessment=assessment, advisory=advisory, advisory_public=advisory_public,
                    )
                except (OSError, ValueError, AttributeError, sqlite3.Error):
                    result["review_details_status"] = "OPPORTUNITY_DETAILS_UNAVAILABLE"
            return result

        if now >= fresh_until:
            return finish("EXPIRED", "EVENT_STALE")
        if utc_milliseconds(event.evaluated_utc) > now:
            return finish("REJECTED", "EVENT_SEVERITY_OR_CLOCK")

        try:
            card, context = load_card(event)
            base_cards = render_event_cards_v2(card, context, event)
            bound_card = card
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            return finish("REJECTED", "SOURCE_BINDING")

        extra = {}
        if load_context is not None:
            try:
                loaded = load_context(event, card, context)
                if type(loaded) is dict:
                    extra = loaded
            except Exception:
                extra = {}

        assessment = extra.get("assessment")
        positions = tuple(extra.get("positions") or ())
        open_orders = tuple(extra.get("open_orders") or ())
        sizing = extra.get("sizing")
        journal_notes = tuple(extra.get("journal_notes") or ())
        account_risk = extra.get("account_risk")

        # Read account context and optional AccountRiskSnapshotV1 / PositionSnapshotV1 from provider.
        try:
            account = self.account_provider.read()
            if type(account) is not AccountContextV1:
                raise ValueError("ACCOUNT_CONTEXT_REQUIRED")
            if account.as_of_utc is not None:
                age = now - utc_milliseconds(account.as_of_utc)
                if age < 0 or (account.status == "FRESH" and age > MAX_FRESH_ACCOUNT_MS):
                    raise ValueError("ACCOUNT_SNAPSHOT_CLOCK")
            if account_risk is None and hasattr(self.account_provider, "read_risk"):
                account_risk = self.account_provider.read_risk()
            if not positions and hasattr(self.account_provider, "read_positions"):
                positions = tuple(self.account_provider.read_positions())
        except Exception:
            return finish("REJECTED", "ACCOUNT_CONTEXT_INVALID", cards=base_cards)

        advisory_public = account.status != "FRESH" and not any(
            (account_risk, positions, open_orders, sizing, journal_notes)
        )
        tier, tier_reasons = route_advisory_tier(
            event, card=card, assessment=assessment, positions=positions, critical_alert=False,
        )
        if tier == "ZERO":
            return finish(
                "REJECTED", "ROUTED_ZERO_NO_LLM", cards=base_cards,
                tier="ZERO", tier_reasons=tier_reasons, card_a_delivery_ready=False,
            )

        selected_model = policy.model_for_tier(tier)
        is_proactive_opportunity = event.market_status in ("WATCH", "EXECUTABLE")

        def fallback_v2(reason, now_ms):
            adv = fallback_advisory_v2(
                event, account, tier=tier, model_requested=selected_model, now_ms=now_ms,
            )
            fallback_cards = render_event_cards_v2(
                card, context, event, advisory=adv, delivery_label=DELIVERY_LABEL_FALLBACK,
            )
            return finish(
                "REJECTED",
                reason,
                advisory=adv,
                cards=fallback_cards,
                tier=tier,
                tier_reasons=tier_reasons,
                delivery_label=DELIVERY_LABEL_FALLBACK,
                card_a_delivery_ready=is_proactive_opportunity,
            )

        auth_numbers = build_authoritative_numbers(
            event, card=card, assessment=assessment, account_risk=account_risk,
            positions=positions, open_orders=open_orders, sizing=sizing,
        )
        prompt = advisory_prompt_v2(
            event, account, tier=tier, card=card, market_context=context, assessment=assessment,
            account_risk=account_risk, positions=positions, open_orders=open_orders,
            sizing=sizing, journal_notes=journal_notes,
        )
        if len(prompt) > policy.max_input_tokens:
            return fallback_v2("INPUT_BUDGET", now)

        if not approved():
            return finish("REJECTED", "AUTHORITY_CHANGED", tier=tier, tier_reasons=tier_reasons)
        now = clock_ms()
        if now >= fresh_until:
            return finish("EXPIRED", "EVENT_STALE")
        if not self._backend_slot.acquire(blocking=False):
            return fallback_v2("BACKEND_BUSY", now)
        try:
            reservation = self.bus.reserve_invocation(
                claim, now_ms=now, daily_cap=policy.daily_call_cap,
                cooldown_seconds=policy.symbol_cooldown_seconds,
            )
            now = clock_ms()
        except BaseException:
            self._backend_slot.release()
            raise
        if reservation != "RESERVED" or now >= fresh_until:
            self._backend_slot.release()
            if reservation == "ALREADY_RESERVED":
                return outcome("PENDING", reservation, tier=tier, tier_reasons=tier_reasons)
            if now >= fresh_until or reservation == "LEASE_LOST":
                return finish("EXPIRED", "EVENT_STALE")
            return fallback_v2(reservation, now)

        invoked_ms = now
        state, reply = self._invoke(
            prompt, min(policy.timeout_ms, fresh_until - invoked_ms), model_requested=selected_model,
        )
        now = clock_ms()
        if now < invoked_ms:
            return finish("REJECTED", "INVOCATION_CLOCK_REGRESSION")
        if now >= fresh_until:
            return finish("EXPIRED", "EVENT_STALE")
        if not approved():
            return finish("REJECTED", "AUTHORITY_CHANGED")
        if state != "RETURNED":
            return fallback_v2(state, now)
        try:
            advisory = verify_advisory_v2(
                reply, event, account, tier=tier, authoritative_numbers=auth_numbers,
                model_requested=selected_model, now_ms=now, max_output_tokens=policy.max_output_tokens,
            )
            verified_cards = render_event_cards_v2(
                card, context, event, advisory=advisory, delivery_label=DELIVERY_LABEL_VERIFIED,
            )
        except ValueError:
            return fallback_v2("VERIFIER_REJECTED", now)
        return finish(
            "DISPATCHED",
            "DRY_RUN_VERIFIED",
            advisory=advisory,
            cards=verified_cards,
            tier=tier,
            tier_reasons=tier_reasons,
            delivery_label=DELIVERY_LABEL_VERIFIED,
            card_a_delivery_ready=True,
        )
