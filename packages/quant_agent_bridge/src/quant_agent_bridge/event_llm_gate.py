"""Opt-in event dispatch with durable quota and fail-closed dry-run rendering."""

import re
import sqlite3
import time
from dataclasses import dataclass, fields
from queue import Empty, Queue
from threading import Lock, Thread
from typing import Literal

from quant_core.account_context import (
    AccountRiskSnapshotV1,
    OpenOrderSnapshotV1,
    PositionSnapshotV1,
)
from quant_core.event_bus import (
    MAX_COOLDOWN_SECONDS,
    MAX_DAILY_CALLS,
    EventBus,
    advisory_outcome_fields,
)
from quant_core.monitoring_contracts import (
    AccountContextV1,
    LockedAccountContextProvider,
    utc_milliseconds,
)
from quant_core.opportunity_triage import (
    OpportunityAssessmentV1,
    validate_opportunity_assessment_v1,
)
from quant_core.portfolio_risk import OwnerRiskPolicy, PositionSizingV1
from quant_core.position_guardian import DELIVERY_LABEL_NO_LLM, GuardianAlertV1

from .advisory_policy import AdvisoryMetadataV1, require_advisory_metadata_binding
from .candidate_events import require_event_card_binding
from .event_advisory import (
    DELIVERY_LABEL_FALLBACK,
    DELIVERY_LABEL_VERIFIED,
    FIXTURE_MODEL,
    PROVIDER_USAGE_MINIMUMS,
    WATCH_ADVISORY_POLICY_INELIGIBLE,
    AdvisoryBackend,
    BackendReply,
    NativeHermesAdvisoryBackend,
    advisory_prompt,
    advisory_prompt_v2,
    build_authoritative_numbers,
    estimate_tokens,
    fallback_advisory_v2,
    is_watch_advisory_eligible_assessment,
    rejected_advisory,
    route_advisory_tier,
    valid_model,
    valid_provider_usage,
    verify_advisory,
    verify_advisory_v2,
    visible_reply_within_budget,
)
from .feishu_card import (
    render_event_advisory,
    render_event_cards,
    render_event_cards_v2,
    render_guardian_alert_card,
    render_opportunity_candidate,
)
from .opportunity_watchlist import WATCHLIST_DB, OpportunityWatchlist
from .unified_opportunity_view import (
    DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY,
    RENDER_MODE_DUAL_CARD,
    RENDER_MODE_UNIFIED_PREMIUM_V4,
    RENDER_MODES,
)

MAX_FRESH_ACCOUNT_MS = 300_000


def _authorized(check):
    try:
        return (check() if callable(check) else check) is True
    except Exception:
        return False


def _assessment_identity_bound(assessment, event):
    if type(assessment) is not OpportunityAssessmentV1:
        return None
    try:
        verified = validate_opportunity_assessment_v1(assessment.to_json_object())
    except (TypeError, ValueError):
        return None
    if (event.episode_id is None
            or (verified.symbol, verified.source_card_id, verified.tick_utc, verified.market_status)
            != (event.symbol, event.source_card_id, event.tick_utc, event.market_status)
            or f"episode:{event.episode_id}" not in verified.evidence_refs):
        return None
    return verified


def _bound_assessment(assessment, event, *, card=None):
    verified = _assessment_identity_bound(assessment, event)
    if verified is None:
        return False
    return verified.admitted or is_watch_advisory_eligible_assessment(verified, event=event, card=card)


def _typed_rows(value, row_type):
    if type(value) not in (list, tuple) or any(type(item) is not row_type for item in value):
        raise ValueError("ADVISORY_CONTEXT_INVALID")
    return tuple(value)


@dataclass(frozen=True, slots=True)
class EventAdvisoryPolicy:
    enabled: bool = False
    symbol_cooldown_seconds: int = 900
    daily_call_cap: int = 12
    max_event_age_seconds: int = 300
    max_input_tokens: int = 4096
    max_output_tokens: int = 512
    timeout_ms: int = 5000
    max_events_per_cycle: int = 5
    model_requested: str = FIXTURE_MODEL
    advisory_version: Literal["v1", "v2"] = "v1"
    fast_model_requested: str | None = None
    strong_model_requested: str | None = None
    native_provider: str | None = None
    render_mode: Literal["DUAL_CARD", "UNIFIED_PREMIUM_V4"] = RENDER_MODE_DUAL_CARD
    max_hermes_session_tokens: int | None = None
    max_hermes_session_input_tokens: int | None = None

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
        for cap in (self.max_hermes_session_tokens, self.max_hermes_session_input_tokens):
            if cap is not None and (type(cap) is not int or not 1 <= cap <= 10_000_000):
                raise ValueError("INVALID_EVENT_ADVISORY_POLICY")
        if (type(self.enabled) is not bool or not valid_model(self.model_requested)
                or self.advisory_version not in ("v1", "v2")
                or self.render_mode not in RENDER_MODES
                or (self.render_mode == RENDER_MODE_UNIFIED_PREMIUM_V4 and self.advisory_version != "v2")
                or (self.native_provider is not None and (
                    self.advisory_version != "v2" or type(self.native_provider) is not str
                    or re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", self.native_provider) is None
                    or any(isinstance(model, str) and model.startswith("fixture")
                           for model in (self.model_requested, self.fast_model_requested, self.strong_model_requested))
                ))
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


    def reply_budget_reason(self, reply: BackendReply, *, request_input_max=None,
                            visible_output_max=None, session_default=None) -> str | None:
        if not valid_provider_usage(reply):
            return "INVALID_PROVIDER_USAGE"
        request_cap = self.max_input_tokens if request_input_max is None else request_input_max
        visible_cap = self.max_output_tokens if visible_output_max is None else visible_output_max
        if reply.input_tokens_scope == "REQUEST":
            if reply.input_tokens is not None and reply.input_tokens > request_cap:
                return "INPUT_TOKEN_BUDGET" if request_input_max is not None else "PROVIDER_TOKEN_BUDGET"
        elif (self.max_hermes_session_input_tokens is not None and reply.input_tokens is not None
              and reply.input_tokens > self.max_hermes_session_input_tokens):
            return "HERMES_SESSION_INPUT_TOKEN_BUDGET"
        if type(reply.output) is bytes and not visible_reply_within_budget(reply, visible_cap):
            return "VISIBLE_TOKEN_LIMIT" if visible_output_max is not None else "PROVIDER_TOKEN_BUDGET"
        cap = self.max_hermes_session_tokens
        session_scoped = reply.output_tokens_scope == "HERMES_SESSION"
        if cap is None and session_scoped:
            cap = session_default
        if cap is not None:
            if not session_scoped or reply.total_tokens is None:
                return "HERMES_SESSION_USAGE_UNKNOWN"
            if reply.total_tokens > cap:
                return "HERMES_SESSION_TOKEN_BUDGET"
        return None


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

        started = time.monotonic_ns()
        deadline = started + timeout_ms * 1_000_000
        try:
            Thread(target=generate, name="event-advisory-backend", daemon=True).start()
        except RuntimeError:
            self._backend_slot.release()
            return "BACKEND_ERROR", None, 0, "UNKNOWN"
        try:
            response = result.get(timeout=max(0, deadline - time.monotonic_ns()) / 1_000_000_000)
        except Empty:
            response = ("BACKEND_TIMEOUT", None)
        completed = time.monotonic_ns()
        state, reply = response if completed < deadline else ("BACKEND_TIMEOUT", None)
        return state, reply, 1, (completed - started + 999_999) // 1_000_000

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
            if stamp < now or stamp >= fresh_until:
                status, reason, advisory, cards = "EXPIRED", "EVENT_STALE", None, None
            elif cards is not None and not approved():
                status, reason, advisory, cards = "REJECTED", "AUTHORITY_CHANGED", None, None
            payload = advisory.to_json_object() if advisory is not None else None
            saved = self.bus.finish_claim(claim, status, reason, now_ms=stamp, advisory=payload)
            if not saved:
                return outcome("EXPIRED", "LEASE_LOST")
            return outcome(status, reason, payload=payload, cards=cards)

        def outcome(status, reason, *, payload=None, cards=None):
            result = {"event_id": event.event_id, "status": status, "reason": reason, **advisory_outcome_fields(payload)}
            if status == "READY_FOR_DELIVERY":
                result["delivery_status"] = status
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
        input_overhead = getattr(self.backend, "input_overhead", 0)
        if type(input_overhead) is not int or input_overhead < 0:
            return finish("REJECTED", "INPUT_OVERHEAD_INVALID", cards=cards)
        if estimate_tokens(prompt) + input_overhead > policy.max_input_tokens:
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
        state, reply, _, _ = self._invoke(prompt, min(policy.timeout_ms, fresh_until - invoked_ms))
        now = clock_ms()
        if now < invoked_ms:
            return finish("REJECTED", "INVOCATION_CLOCK_REGRESSION")
        if now >= fresh_until:
            return finish("EXPIRED", "EVENT_STALE")
        if not approved():
            return finish("REJECTED", "AUTHORITY_CHANGED")
        if state != "RETURNED":
            return fallback(state, now)
        if type(reply) is BackendReply and (reason := policy.reply_budget_reason(reply)):
            return fallback(reason, now)
        try:
            advisory = verify_advisory(reply, event, account, model_requested=policy.model_requested,
                                       now_ms=now, max_output_tokens=policy.max_output_tokens)
            cards["card_b"] = render_event_advisory(event, advisory)
        except ValueError:
            return fallback("VERIFIER_REJECTED", now)
        return finish("READY_FOR_DELIVERY", "DRY_RUN_VERIFIED", advisory=advisory, cards=cards)

    def emit_critical_alert(self, alert: GuardianAlertV1, *, clock_ms,
                            delivery_authorized=False, sender=None) -> dict:
        """Disclose a fresh deterministic alert once, with an optional acknowledging sender."""
        if type(alert) is not GuardianAlertV1 or alert.severity != "CRITICAL":
            raise ValueError("CRITICAL_GUARDIAN_ALERT_REQUIRED")
        result = {
            "alert_id": alert.alert_id,
            "symbol": alert.symbol,
            "alert_type": alert.alert_type,
            "severity": alert.severity,
            "routing_tier": "ZERO",
            "bypass_llm": True,
            "delivery_label": DELIVERY_LABEL_NO_LLM,
            "card_a_delivery_ready": False,
            "advisory_status": "NOT_GENERATED",
            "status": "NOT_SENT",
            "delivery_status": "NOT_SENT",
            "card_a": None,
            "card_b": None,
        }
        generated = utc_milliseconds(alert.generated_utc)
        expires = generated + self.policy.max_event_age_seconds * 1000

        def check_delivery():
            if not self.policy.enabled or not _authorized(delivery_authorized):
                return "DELIVERY_NOT_AUTHORIZED", None
            now = clock_ms()
            if not generated <= now < expires:
                return "ALERT_STALE", None
            return None, now

        reason, _ = check_delivery()
        if reason is not None:
            return result | {"reason": reason}
        card = render_guardian_alert_card(alert)
        reason, now = check_delivery()
        if reason is not None:
            return result | {"reason": reason}
        if not self.bus.reserve_guardian_delivery(alert.alert_id, now_ms=now, expires_ms=expires):
            return result | {"reason": "DUPLICATE_ALERT"}
        reason, _ = check_delivery()
        if reason is not None:
            return result | {"reason": reason}
        if sender is not None:
            try:
                sent = sender(alert.alert_id, card) is True
            except Exception:
                sent = False
            if not sent:
                return result | {"reason": "DELIVERY_UNCONFIRMED"}
            return result | {"status": "SENT", "delivery_status": "SENT", "reason": "SENDER_ACKNOWLEDGED"}
        return result | {
            "status": "READY_NO_LLM", "delivery_status": "READY_NO_LLM",
            "reason": "CRITICAL_ALERT_LLM_BYPASSED", "card_a_delivery_ready": True, "card_a": card,
        }

    @staticmethod
    def _validated_account_context(account, now):
        if type(account) is not AccountContextV1:
            raise ValueError("ACCOUNT_CONTEXT_REQUIRED")
        if account.as_of_utc is not None:
            age = now - utc_milliseconds(account.as_of_utc)
            if age < 0 or (account.status == "FRESH" and age > MAX_FRESH_ACCOUNT_MS):
                raise ValueError("ACCOUNT_SNAPSHOT_CLOCK")
        return account

    def run_one_v2(
        self,
        *,
        clock_ms,
        load_card,
        authorized=lambda: True,
        load_context=None,
        delivery_authorized=None,
        retain_watchlist=True,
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
            return self.emit_critical_alert(
                critical_alert, clock_ms=clock_ms, delivery_authorized=delivery_authorized,
            )

        policy = self.policy
        if delivery_authorized is None:
            delivery_authorized = authorized

        if not policy.enabled or not _authorized(delivery_authorized):
            return None
        now = clock_ms()
        claim = self.bus.claim(now_ms=now, lease_ms=policy.timeout_ms + 5000)
        if claim is None:
            return None
        event = claim.event
        fresh_until = min(claim.deadline_ms, utc_milliseconds(event.tick_utc) + policy.max_event_age_seconds * 1000)

        usage = {
            "calls": 0,
            "request_input_tokens": "UNKNOWN",
            "request_input_tokens_scope": "REQUEST",
            "input_tokens": "UNKNOWN",
            "output_tokens": "UNKNOWN",
            "total_tokens": "UNKNOWN",
            "wall_ms": "UNKNOWN",
        }

        def outcome(status, reason, *, payload=None, cards=None, tier=None, tier_reasons=(),
                    delivery_label=None, card_a_delivery_ready=False):
            result = {
                "event_id": event.event_id,
                "status": status,
                "reason": reason,
                **advisory_outcome_fields(payload),
                "card_a_delivery_ready": card_a_delivery_ready,
                "provider_usage": dict(usage),
            }
            if card_a_delivery_ready:
                result["delivery_status"] = "READY_FOR_DELIVERY"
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
                if "card_unified" in cards:
                    result["card_unified"] = cards["card_unified"]
                if "render_mode" in cards:
                    result["render_mode"] = cards["render_mode"]
            return result

        bound_card = assessment = None
        advisory_public = False

        def finish(status, reason, *, advisory=None, cards=None, tier=None, tier_reasons=(),
                   delivery_label=None, card_a_delivery_ready=False):
            delivery_revoked = (cards is not None or advisory is not None) and not _authorized(delivery_authorized)
            stamp = clock_ms()
            if stamp < now or stamp >= fresh_until:
                status, reason, advisory, cards, delivery_label, card_a_delivery_ready = (
                    "EXPIRED", "EVENT_STALE", None, None, None, False
                )
            elif delivery_revoked:
                status, reason, advisory, cards, delivery_label, card_a_delivery_ready = (
                    "REJECTED", "DELIVERY_AUTHORITY_CHANGED", None, None, None, False
                )
            payload = advisory.to_json_object() if advisory is not None else None
            saved = self.bus.finish_claim(claim, status, reason, now_ms=stamp, advisory=payload)
            if not saved:
                return outcome("EXPIRED", reason if status == "EXPIRED" else "LEASE_LOST")
            result = outcome(
                status, reason, payload=payload, cards=cards, tier=tier, tier_reasons=tier_reasons,
                delivery_label=delivery_label, card_a_delivery_ready=card_a_delivery_ready,
            )
            if card_a_delivery_ready and not _authorized(delivery_authorized):
                return outcome("REJECTED", "DELIVERY_AUTHORITY_CHANGED")
            if clock_ms() >= fresh_until:
                return outcome("EXPIRED", "EVENT_STALE")
            if retain_watchlist and card_a_delivery_ready and bound_card is not None:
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
            require_event_card_binding(event, card, context)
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

        advisory_metadata = extra.get("advisory_metadata")
        expected_policy_version = extra.get("expected_policy_version")
        if expected_policy_version is not None and type(expected_policy_version) is not str:
            return finish("REJECTED", "ADVISORY_CONTEXT_INVALID")
        if advisory_metadata is not None and type(advisory_metadata) is not AdvisoryMetadataV1:
            return finish("REJECTED", "ADVISORY_CONTEXT_INVALID")
        binding_sizing = extra.get("binding_sizing", extra.get("sizing"))
        if binding_sizing is not None and type(binding_sizing) is not PositionSizingV1:
            return finish("REJECTED", "ADVISORY_CONTEXT_INVALID")
        risk_policy = extra.get("risk_policy")
        if risk_policy is not None and type(risk_policy) is not OwnerRiskPolicy:
            return finish("REJECTED", "ADVISORY_CONTEXT_INVALID")
        atr_4h = extra.get("atr_4h")
        router_state = extra.get("router_state")
        if router_state is not None and not isinstance(router_state, dict):
            return finish("REJECTED", "ADVISORY_CONTEXT_INVALID")
        exit_fractions = extra.get("exit_fractions")
        runner_note = extra.get("runner_note")
        instrument_leverage = extra.get("instrument_leverage")
        revision = extra.get("revision")
        try:
            require_advisory_metadata_binding(
                advisory_metadata,
                card=card,
                event=event,
                now_ms=now,
                expected_policy_version=expected_policy_version,
                authoritative_policy=extra.get("authoritative_policy"),
                sizing=binding_sizing,
            )
        except ValueError as exc:
            code = str(exc)
            tier_reasons = (
                advisory_metadata.eligibility_veto_reasons
                if code == "ADVISORY_ELIGIBILITY_VETOED" and advisory_metadata is not None
                else (code,)
            )
            return finish("REJECTED", code, tier="ZERO", tier_reasons=tier_reasons)

        is_proactive_opportunity = event.market_status in ("WATCH", "EXECUTABLE")
        assessment = extra.get("assessment")
        if is_proactive_opportunity and not _bound_assessment(assessment, event, card=card):
            verified = _assessment_identity_bound(assessment, event)
            if verified is not None and not verified.admitted and verified.market_status == "WATCH":
                return finish(
                    "REJECTED",
                    "ASSESSMENT_UNVERIFIED",
                    tier="ZERO",
                    tier_reasons=(WATCH_ADVISORY_POLICY_INELIGIBLE,),
                    delivery_label=DELIVERY_LABEL_DETERMINISTIC_CORE_ONLY,
                )
            return finish("REJECTED", "ASSESSMENT_UNVERIFIED")
        if is_proactive_opportunity:
            episode = card.get("episode") or {}
            expiry = episode.get("expires_at_ms")
            if episode.get("episode_id") != event.episode_id or type(expiry) is not int:
                return finish("REJECTED", "ASSESSMENT_UNVERIFIED")
            fresh_until = min(fresh_until, expiry)
            if clock_ms() >= fresh_until:
                return finish("EXPIRED", "EVENT_STALE")
        else:
            assessment = None
        positions = ()
        account = LockedAccountContextProvider().read()
        account_error = False
        try:
            supplied = extra.get("account_context")
            context_account = self.account_provider.read() if supplied is None else supplied
            context_account = self._validated_account_context(context_account, now)
            account_risk = extra.get("account_risk")
            if account_risk is None and supplied is None and hasattr(self.account_provider, "read_risk"):
                account_risk = self.account_provider.read_risk()
            if account_risk is not None and type(account_risk) is not AccountRiskSnapshotV1:
                raise ValueError("ADVISORY_CONTEXT_INVALID")
            if account_risk is not None and account_risk.freshness == "FRESH" and (
                context_account.status != "FRESH" or account_risk.captured_utc != context_account.as_of_utc
            ):
                raise ValueError("ADVISORY_CONTEXT_INVALID")
            rows = extra.get("positions", ())
            if "positions" not in extra and supplied is None and hasattr(self.account_provider, "read_positions"):
                rows = self.account_provider.read_positions()
            positions = _typed_rows(rows, PositionSnapshotV1)
            open_orders = _typed_rows(extra.get("open_orders", ()), OpenOrderSnapshotV1)
            journal_notes = _typed_rows(extra.get("journal_notes", ()), str)
            sizing = extra.get("sizing")
            if sizing is not None and (type(sizing) is not PositionSizingV1 or sizing.symbol not in (event.symbol, None)):
                raise ValueError("ADVISORY_CONTEXT_INVALID")
            account = context_account
        except Exception:
            account_error = True

        tier, tier_reasons = route_advisory_tier(
            event, card=card, assessment=assessment, positions=positions, advisory_metadata=advisory_metadata,
            now_ms=now, expected_policy_version=expected_policy_version,
        )
        if tier == "ZERO":
            return finish("REJECTED", "ROUTED_ZERO_NO_LLM", tier=tier, tier_reasons=tier_reasons)
        selected_model = policy.model_for_tier(tier)

        def _compose_cards(*, adv, label, now_ms):
            if policy.render_mode == RENDER_MODE_UNIFIED_PREMIUM_V4:
                composed = render_opportunity_candidate(
                    card,
                    render_mode=RENDER_MODE_UNIFIED_PREMIUM_V4,
                    market_context=context,
                    event=event,
                    advisory=adv,
                    delivery_label=label,
                    advisory_metadata=advisory_metadata,
                    authoritative_policy=extra.get("authoritative_policy"),
                    sizing=binding_sizing,
                    assessment=assessment,
                    risk_policy=risk_policy,
                    instrument_leverage=instrument_leverage,
                    atr_4h=atr_4h,
                    router_state=router_state,
                    exit_fractions=exit_fractions,
                    runner_note=runner_note,
                    revision=revision,
                    now_ms=now_ms,
                    expected_policy_version=expected_policy_version,
                )
                return {
                    "render_mode": RENDER_MODE_UNIFIED_PREMIUM_V4,
                    "card_unified": composed["card_unified"],
                    "card_a": None,
                    "card_b": None,
                }
            return render_event_cards_v2(
                card, context, event, advisory=adv, delivery_label=label,
                advisory_metadata=advisory_metadata, now_ms=now_ms,
                expected_policy_version=expected_policy_version,
            )

        def fallback_v2(reason, now_ms):
            if not is_proactive_opportunity:
                return finish("REJECTED", reason, tier=tier, tier_reasons=tier_reasons)
            adv = fallback_advisory_v2(
                event, account, tier=tier, model_requested=selected_model, now_ms=now_ms,
            )
            try:
                fallback_cards = _compose_cards(adv=adv, label=DELIVERY_LABEL_FALLBACK, now_ms=now_ms)
            except (KeyError, TypeError, ValueError):
                return finish("REJECTED", "SOURCE_BINDING")
            return finish(
                "READY_FOR_DELIVERY", reason, advisory=adv, cards=fallback_cards,
                tier=tier, tier_reasons=tier_reasons, delivery_label=DELIVERY_LABEL_FALLBACK,
                card_a_delivery_ready=True,
            )

        if account_error:
            return fallback_v2("ACCOUNT_CONTEXT_INVALID", now)
        public_only = isinstance(self.backend, NativeHermesAdvisoryBackend) and self.backend.public_only
        if public_only:
            usage.update(physical_calls="UNKNOWN", usage_provenance="UNKNOWN")
            account = LockedAccountContextProvider().read()
            account_risk, positions, open_orders, sizing, journal_notes = None, (), (), None, ()
            # The assessment may contain scores derived from account exposure.
            model_assessment = None
        else:
            model_assessment = assessment
        advisory_public = account.status != "FRESH" and not any(
            (account_risk, positions, open_orders, sizing, journal_notes)
        )
        if not _authorized(authorized):
            return fallback_v2("PROVIDER_NOT_AUTHORIZED", now)
        try:
            auth_numbers = build_authoritative_numbers(
                event, card=card, assessment=model_assessment, account_risk=account_risk,
                positions=positions, open_orders=open_orders, sizing=sizing,
                risk_policy=risk_policy, atr_4h=atr_4h, market_context=context,
            )
            prompt = advisory_prompt_v2(
                event, account, tier=tier, card=card, market_context=context, assessment=model_assessment,
                account_risk=account_risk, positions=positions, open_orders=open_orders,
                sizing=sizing, journal_notes=journal_notes, public_only=public_only,
                advisory_metadata=advisory_metadata, now_ms=now,
                expected_policy_version=expected_policy_version,
                risk_policy=risk_policy, atr_4h=atr_4h,
            )
        except (TypeError, ValueError):
            return fallback_v2("ADVISORY_CONTEXT_INVALID", now)
        input_overhead = getattr(self.backend, "input_overhead", 0)
        if type(input_overhead) is not int or input_overhead < 0:
            return fallback_v2("INPUT_OVERHEAD_INVALID", now)
        usage["request_input_tokens"] = estimate_tokens(prompt) + input_overhead
        if usage["request_input_tokens"] > policy.max_input_tokens:
            return fallback_v2("INPUT_BUDGET", now)

        if not _authorized(authorized):
            return fallback_v2("PROVIDER_NOT_AUTHORIZED", now)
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

        approved = _authorized(authorized)
        invoked_ms = clock_ms()
        if not now <= invoked_ms < fresh_until or not approved:
            self._backend_slot.release()
            if not now <= invoked_ms < fresh_until:
                return finish("EXPIRED", "EVENT_STALE")
            return fallback_v2("PROVIDER_NOT_AUTHORIZED", invoked_ms)
        state, reply, calls, wall_ms = self._invoke(
            prompt, min(policy.timeout_ms, fresh_until - invoked_ms), model_requested=selected_model,
        )
        usage.update(calls=calls, wall_ms=wall_ms)
        now = clock_ms()
        if now < invoked_ms:
            return finish("REJECTED", "INVOCATION_CLOCK_REGRESSION")
        if now >= fresh_until:
            return finish("EXPIRED", "EVENT_STALE")
        if not _authorized(authorized):
            return fallback_v2("PROVIDER_NOT_AUTHORIZED", now)
        if state != "RETURNED":
            return fallback_v2(state, now)
        if type(reply) is BackendReply:
            if not valid_provider_usage(reply):
                return fallback_v2("INVALID_PROVIDER_USAGE", now)
            if reply.input_tokens_scope == "HERMES_SESSION" or reply.output_tokens_scope == "HERMES_SESSION":
                usage["usage_provenance"] = "HERMES_NORMALIZED_SESSION_COUNTERS"
            usage["input_tokens_scope"] = reply.input_tokens_scope
            usage["output_tokens_scope"] = reply.output_tokens_scope
            usage.update({
                "provider_requested": reply.provider_requested,
                "model_requested": reply.model_requested,
                "provider_executed": reply.provider_executed,
                "model_executed": reply.model_executed,
                "physical_session_id": reply.physical_session_id,
                "execution_provenance": reply.execution_provenance,
                "identity_verified": reply.identity_verified,
                "identity_verification_reason": reply.identity_verification_reason,
                "isolation_verified": reply.isolation_verified,
            })
            for field in PROVIDER_USAGE_MINIMUMS:
                count = getattr(reply, field)
                usage[field] = "UNKNOWN" if count is None else count
            if reason := policy.reply_budget_reason(reply):
                return fallback_v2(reason, now)
        try:
            advisory = verify_advisory_v2(
                reply, event, account, tier=tier, authoritative_numbers=auth_numbers,
                model_requested=selected_model, now_ms=now, max_output_tokens=policy.max_output_tokens,
                require_evidence_refs=True, advisory_metadata=advisory_metadata,
                expected_policy_version=expected_policy_version,
            )
            verified_cards = _compose_cards(adv=advisory, label=DELIVERY_LABEL_VERIFIED, now_ms=now)
        except ValueError:
            return fallback_v2("VERIFIER_REJECTED", now)
        return finish(
            "READY_FOR_DELIVERY",
            "DRY_RUN_VERIFIED",
            advisory=advisory,
            cards=verified_cards,
            tier=tier,
            tier_reasons=tier_reasons,
            delivery_label=DELIVERY_LABEL_VERIFIED,
            card_a_delivery_ready=True,
        )
