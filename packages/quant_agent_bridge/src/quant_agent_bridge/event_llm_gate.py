"""Opt-in event dispatch with durable quota and fail-closed dry-run rendering."""

from dataclasses import dataclass, fields
from queue import Empty, Queue
import sqlite3
from threading import Lock, Thread
import time

from quant_core.event_bus import MAX_COOLDOWN_SECONDS, MAX_DAILY_CALLS, EventBus, advisory_outcome_fields
from quant_core.monitoring_contracts import AccountContextV1, LockedAccountContextProvider, utc_milliseconds

from .event_advisory import (
    FIXTURE_MODEL, AdvisoryBackend, advisory_prompt, rejected_advisory, valid_model, verify_advisory,
)
from .feishu_card import render_event_advisory, render_event_cards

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

    def __post_init__(self):
        bounds = (
            (self.symbol_cooldown_seconds, 0, MAX_COOLDOWN_SECONDS),
            (self.daily_call_cap, 1, MAX_DAILY_CALLS),
            (self.max_event_age_seconds, 30, 900),
            (self.max_input_tokens, 128, 8192),
            (self.max_output_tokens, 128, 2048),
            (self.timeout_ms, 1, 10_000),
            (self.max_events_per_cycle, 1, 5),
        )
        if (type(self.enabled) is not bool or not valid_model(self.model_requested)
                or any(type(value) is not int or not lower <= value <= upper
                       for value, lower, upper in bounds)):
            raise ValueError("INVALID_EVENT_ADVISORY_POLICY")

    @classmethod
    def parse(cls, obj):
        if type(obj) is not dict or obj.keys() - {field.name for field in fields(cls)}:
            raise ValueError("INVALID_EVENT_ADVISORY_POLICY_FIELDS")
        return cls(**obj)


class EventAdvisoryGate:
    def __init__(self, bus: EventBus, policy: EventAdvisoryPolicy, backend: AdvisoryBackend, *, account_provider=None):
        self.bus = bus
        self.policy = policy
        self.backend = backend
        self.account_provider = account_provider if account_provider is not None else LockedAccountContextProvider()
        # A backend that ignores its timeout can occupy one slot. Its late
        # output can never reach the verifier or the durable dispatch path.
        self._backend_slot = Lock()

    def _invoke(self, prompt, timeout_ms):
        result = Queue(maxsize=1)

        def generate():
            try:
                reply = self.backend.generate(
                    prompt, model_requested=self.policy.model_requested, max_input_tokens=self.policy.max_input_tokens,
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
