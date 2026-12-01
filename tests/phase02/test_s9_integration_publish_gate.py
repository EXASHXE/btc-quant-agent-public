"""SYNTHETIC_QA_ONLY offline tests for the isolated S9 pre-visibility bridge seam.

IMPORTANT BOUNDARY NOTICE:
All tests in this module exercise a SYNTHETIC_FAKE_VERIFIER_ONLY test double
against `quant_agent_bridge.s9_publication`. Passing these tests proves ONLY
adapter validation, fail-closed gating, fresh recheck behavior, determinism,
and dual-identity DeliveryKey preservation. It does NOT claim real S9 verifier
authenticity, real StrategyRuntime integration, cross-database atomicity, or
live external Feishu delivery.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from quant_agent_bridge.outbox import DeliveryKey
from quant_agent_bridge.s9_publication import (
    DEFAULT_MAX_INTENT_AGE_SECONDS,
    S9_DEDUP_SCOPE_IN_PROCESS,
    S9_DUAL_DELIVERY_IDENTITY_SCHEMA,
    S9_FINAL_PUBLICATION_GUARD_SCHEMA,
    S9_NON_PUBLISHABLE_CYCLE_STATUSES,
    S9_PUBLICATION_INTENT_MODE,
    S9_PUBLICATION_INTENT_SCHEMA,
    S9DualDeliveryIdentity,
    S9PublicationGate,
    S9PublicationGateError,
    S9PublicationIntent,
    build_dual_delivery_identity,
    compute_expected_logical_publication_id,
)

T0 = datetime(2026, 11, 29, 2, 0, 0, tzinfo=UTC)


def _hex(label: str) -> str:
    return hashlib.sha256(label.encode("utf-8")).hexdigest()


CYCLE_ID_1 = _hex("synthetic-cycle-1")
CYCLE_ID_2 = _hex("synthetic-cycle-2")
RECEIPT_ID_1 = _hex("synthetic-receipt-1")
RECEIPT_ID_2 = _hex("synthetic-receipt-2")
RECOVERY_ID_1 = _hex("synthetic-recovery-1")
RECOVERY_ID_2 = _hex("synthetic-recovery-2")
SELECTION_SHA_1 = _hex("synthetic-selection-1")
APPROVAL_SHA_1 = _hex("synthetic-approval-1")
CARD_BTC = _hex("synthetic-card-btc")
CARD_ETH = _hex("synthetic-card-eth")
CARD_SHADOW = _hex("synthetic-card-shadow")
CARD_DIGEST_BTC = _hex("synthetic-card-digest-btc")
CARD_DIGEST_ETH = _hex("synthetic-card-digest-eth")
RECEIVE_ID = "oc_synthetic_qa_room"


class _SyntheticCodedError(ValueError):
    """Test-only exception mimicking StrategyContractError / SelectionError .code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


class SyntheticCyclePublishabilityVerifier:
    """SYNTHETIC_FAKE_VERIFIER_ONLY double with mutable outcomes across calls.

    Does NOT represent real S9 StrategyRuntime SQLite verification.
    """

    authenticity = "SYNTHETIC_FAKE_VERIFIER_ONLY"

    def __init__(
        self,
        *,
        cycle_id: str = CYCLE_ID_1,
        status: str = "CYCLE_COMPLETED",
        cycle_receipt_id: str = RECEIPT_ID_1,
        recovery_identity_id: str = RECOVERY_ID_1,
        production_card_ids: tuple[str, ...] = (CARD_BTC, CARD_ETH),
        selection_canonical_sha256: str = SELECTION_SHA_1,
        approval_id: str | None = "appr_synthetic_v1",
        approval_raw_sha256: str | None = APPROVAL_SHA_1,
        classification: str = "UNCHANGED",
        approved: bool = True,
        deferred_next_generation: dict[str, Any] | None = None,
        stale_checked_at_utc: str | None = None,
        raise_exc: Exception | None = None,
        envelope_override: dict[str, Any] | None = None,
    ) -> None:
        self.cycle_id = cycle_id
        self.status = status
        self.cycle_receipt_id = cycle_receipt_id
        self.recovery_identity_id = recovery_identity_id
        self.production_card_ids = list(production_card_ids)
        self.selection_canonical_sha256 = selection_canonical_sha256
        self.approval_id = approval_id
        self.approval_raw_sha256 = approval_raw_sha256
        self.classification = classification
        self.approved = approved
        self.deferred_next_generation = deferred_next_generation
        self.stale_checked_at_utc = stale_checked_at_utc
        self.raise_exc = raise_exc
        self.envelope_override = envelope_override
        self.calls: list[tuple[str, datetime | None]] = []

    def verify_cycle_publishable(
        self, cycle_id: str, *, now_utc: datetime | None = None
    ) -> dict[str, Any]:
        self.calls.append((cycle_id, now_utc))
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.envelope_override is not None:
            return dict(self.envelope_override)
        checked = (
            self.stale_checked_at_utc
            if self.stale_checked_at_utc is not None
            else (now_utc or T0).astimezone(UTC).isoformat().replace("+00:00", "Z")
        )
        logical_pub_id = (
            compute_expected_logical_publication_id(self.cycle_id, self.production_card_ids)
            if self.production_card_ids
            and all(isinstance(c, str) and len(c) == 64 for c in self.production_card_ids)
            and len(set(self.production_card_ids)) == len(self.production_card_ids)
            else _hex("fallback-synthetic-lpub")
        )
        return {
            "cycle_id": self.cycle_id,
            "status": self.status,
            "cycle_receipt_id": self.cycle_receipt_id,
            "logical_publication_id": logical_pub_id,
            "recovery_identity_id": self.recovery_identity_id,
            "production_card_ids": list(self.production_card_ids),
            "final_publication_approval": {
                "schema": S9_FINAL_PUBLICATION_GUARD_SCHEMA,
                "approved": self.approved,
                "classification": self.classification,
                "error_code": None,
                "error_detail": None,
                "cycle_id": self.cycle_id,
                "selection_canonical_sha256": self.selection_canonical_sha256,
                "approval_id": self.approval_id,
                "approval_raw_sha256": self.approval_raw_sha256,
                "checked_at_utc": checked,
                "deferred_next_generation": self.deferred_next_generation,
            },
            "dedup_scope": S9_DEDUP_SCOPE_IN_PROCESS,
            "external_delivery_wired": False,
            "cross_database_atomicity_claimed": False,
        }


def _assert_no_authority_flags(intent: S9PublicationIntent) -> None:
    assert intent.schema == S9_PUBLICATION_INTENT_SCHEMA
    assert intent.mode == S9_PUBLICATION_INTENT_MODE
    assert intent.dedup_scope == S9_DEDUP_SCOPE_IN_PROCESS
    assert intent.send_authority_granted is False
    assert intent.durable_claim_acquired is False
    assert intent.external_delivery_wired is False
    assert intent.cross_database_atomicity_claimed is False
    assert intent.cached_intent_is_approval is False
    assert intent.verifier_authenticity_claimed is False


@pytest.mark.parametrize("status", ["CYCLE_COMPLETED", "CYCLE_RECOVERED_COMPLETED"])
@pytest.mark.parametrize("target_card", [None, CARD_BTC])
def test_synthetic_approved_completed_and_recovered_intents(status, target_card):
    verifier = SyntheticCyclePublishabilityVerifier(status=status)
    gate = S9PublicationGate(verifier)
    card_obj = {"card_id": CARD_BTC, "symbol": "BTCUSDT", "evidence": "SYNTHETIC_QA_ONLY"}

    intent = gate.prepare_publication_intent(
        CYCLE_ID_1,
        card_id=target_card,
        known_shadow_card_ids=(CARD_SHADOW,),
        card=card_obj if target_card is not None else None,
        now_utc=T0,
    )

    _assert_no_authority_flags(intent)
    assert intent.cycle_id == CYCLE_ID_1
    assert intent.cycle_status == status
    assert intent.cycle_receipt_id == RECEIPT_ID_1
    assert intent.recovery_identity_id == RECOVERY_ID_1
    assert intent.production_card_ids == (CARD_BTC, CARD_ETH)
    assert intent.target_card_id == target_card
    assert intent.approval_classification == "UNCHANGED"
    assert intent.checked_at_utc == "2026-11-29T02:00:00Z"
    assert intent.logical_publication_id == compute_expected_logical_publication_id(
        CYCLE_ID_1, (CARD_BTC, CARD_ETH)
    )
    assert verifier.calls == [(CYCLE_ID_1, T0)]


def test_synthetic_next_generation_pending_and_callable_dependency_accepted():
    verifier = SyntheticCyclePublishabilityVerifier(
        classification="NEXT_GENERATION_PENDING",
        deferred_next_generation={
            "selection_id": "sel_next_gen",
            "generation": 2,
            "selection_canonical_sha256": _hex("sel-gen-2"),
            "approval_id": "appr_next_gen",
        },
    )
    # Narrow callable interface (not just an object with .verify_cycle_publishable).
    gate = S9PublicationGate(lambda cid, *, now_utc=None: verifier.verify_cycle_publishable(
        cid, now_utc=now_utc
    ))

    intent = gate.prepare_publication_intent(CYCLE_ID_1, card_id=CARD_ETH, now_utc=T0)
    _assert_no_authority_flags(intent)
    assert intent.approval_classification == "NEXT_GENERATION_PENDING"
    assert intent.target_card_id == CARD_ETH


def test_synthetic_default_fallback_requires_explicit_opt_out_of_approval_binding():
    verifier = SyntheticCyclePublishabilityVerifier(approval_id=None, approval_raw_sha256=None)

    strict_gate = S9PublicationGate(verifier)
    with pytest.raises(S9PublicationGateError, match="^S9_APPROVAL_BINDING_MISSING$"):
        strict_gate.prepare_publication_intent(CYCLE_ID_1, now_utc=T0)

    fallback_gate = S9PublicationGate(verifier, require_explicit_approval=False)
    intent = fallback_gate.prepare_publication_intent(CYCLE_ID_1, now_utc=T0)
    _assert_no_authority_flags(intent)
    assert intent.approval_id is None and intent.approval_raw_sha256 is None


@pytest.mark.parametrize(
    "bad_verifier",
    [
        {"approved": True},
        None,
        "verify_cycle_publishable",
        123,
        [1, 2],
        dict,
        SyntheticCyclePublishabilityVerifier,
    ],
)
def test_untrusted_dictionary_or_non_callable_verifier_rejected(bad_verifier):
    with pytest.raises(S9PublicationGateError, match="^S9_VERIFIER_INVALID$"):
        S9PublicationGate(bad_verifier)


def test_naive_datetime_and_forged_or_dict_intent_rejected():
    verifier = SyntheticCyclePublishabilityVerifier()
    gate = S9PublicationGate(verifier)

    with pytest.raises(S9PublicationGateError, match="^S9_INVALID_ARGUMENT$"):
        gate.prepare_publication_intent(CYCLE_ID_1, now_utc=T0.replace(tzinfo=None))

    intent = gate.prepare_publication_intent(CYCLE_ID_1, card_id=CARD_BTC, now_utc=T0)
    with pytest.raises(S9PublicationGateError, match="^S9_INVALID_INTENT$"):
        gate.recheck_publication_intent(intent.to_dict(), now_utc=T0)  # type: ignore[arg-type]

    for kwargs in (
        {"send_authority_granted": True},
        {"durable_claim_acquired": True},
        {"external_delivery_wired": True},
        {"cross_database_atomicity_claimed": True},
        {"cached_intent_is_approval": True},
        {"verifier_authenticity_claimed": True},
        {"intent_digest": _hex("forged-digest")},
        {"logical_publication_id": _hex("forged-lpub")},
    ):
        forged = dataclasses.replace(intent, **kwargs)
        with pytest.raises(S9PublicationGateError, match="^S9_INTENT_TAMPERED$"):
            gate.recheck_publication_intent(forged, now_utc=T0)


@pytest.mark.parametrize("status", sorted(S9_NON_PUBLISHABLE_CYCLE_STATUSES))
def test_all_non_publishable_cycle_statuses_fail_closed(status):
    verifier = SyntheticCyclePublishabilityVerifier(status=status)
    raw = verifier.verify_cycle_publishable(CYCLE_ID_1, now_utc=T0)
    raw["logical_publication_id"] = None
    raw["production_card_ids"] = []
    gate = S9PublicationGate(SyntheticCyclePublishabilityVerifier(envelope_override=raw))

    with pytest.raises(S9PublicationGateError, match="^S9_CYCLE_NOT_TERMINAL_PUBLISHABLE$"):
        gate.prepare_publication_intent(CYCLE_ID_1, now_utc=T0)


@pytest.mark.parametrize("bad_status", ["COMPLETED", "PUBLISHED", "", 42, None])
def test_unknown_or_invalid_cycle_status_fails_closed(bad_status):
    verifier = SyntheticCyclePublishabilityVerifier(status="CYCLE_COMPLETED")
    raw = verifier.verify_cycle_publishable(CYCLE_ID_1, now_utc=T0)
    raw["status"] = bad_status
    gate = S9PublicationGate(SyntheticCyclePublishabilityVerifier(envelope_override=raw))

    expected = "^S9_ENVELOPE_MALFORMED$" if not isinstance(bad_status, str) else "^S9_STATUS_INVALID$"
    with pytest.raises(S9PublicationGateError, match=expected):
        gate.prepare_publication_intent(CYCLE_ID_1, now_utc=T0)


@pytest.mark.parametrize(
    ("exc_code", "expected_gate_code"),
    [
        ("CYCLE_NOT_PUBLISHABLE", "S9_CYCLE_NOT_PUBLISHABLE"),
        ("APPROVAL_REVOKED_OR_INVALID", "S9_APPROVAL_REVOKED"),
        ("APPROVAL_FILE_MISSING_MID_CYCLE", "S9_APPROVAL_REVOKED"),
        ("APPROVAL_EXPIRED_OR_NOT_YET_VALID", "S9_APPROVAL_EXPIRED"),
        ("APPROVAL_ARTIFACT_HASH_MISMATCH", "S9_APPROVAL_DRIFT_OR_UNAPPROVED"),
        ("APPROVAL_REQUIRED_FOR_EXPLICIT_SELECTION", "S9_APPROVAL_DRIFT_OR_UNAPPROVED"),
        ("UNAPPROVED_SELECTION_GENUINE_FORBIDDEN", "S9_APPROVAL_DRIFT_OR_UNAPPROVED"),
        ("FINAL_PUBLICATION_APPROVAL_MISSING", "S9_APPROVAL_DRIFT_OR_UNAPPROVED"),
        ("CYCLE_RECEIPT_CORRUPTED", "S9_VERIFIER_ERROR"),
    ],
)
def test_verifier_coded_exceptions_mapped_fail_closed_without_leakage(exc_code, expected_gate_code):
    secret = "/root/.quant-v080/synthetic-secret-token"
    verifier = SyntheticCyclePublishabilityVerifier(
        raise_exc=_SyntheticCodedError(exc_code, detail=secret)
    )
    gate = S9PublicationGate(verifier)

    with pytest.raises(S9PublicationGateError) as exc_info:
        gate.prepare_publication_intent(CYCLE_ID_1, now_utc=T0)
    assert exc_info.value.code == expected_gate_code
    assert str(exc_info.value) == expected_gate_code
    assert secret not in str(exc_info.value)
    assert secret not in exc_info.value.reason


def test_generic_verifier_exception_fails_closed_without_leaking_message():
    secret = "cli_secret_value_should_not_leak"
    verifier = SyntheticCyclePublishabilityVerifier(raise_exc=RuntimeError(secret))
    gate = S9PublicationGate(verifier)

    with pytest.raises(S9PublicationGateError) as exc_info:
        gate.prepare_publication_intent(CYCLE_ID_1, now_utc=T0)
    assert exc_info.value.code == "S9_VERIFIER_ERROR"
    assert exc_info.value.reason == "RuntimeError"
    assert secret not in str(exc_info.value) and secret not in exc_info.value.reason


def test_malformed_envelopes_and_flags_fail_closed():
    base_verifier = SyntheticCyclePublishabilityVerifier()

    def _base() -> dict[str, Any]:
        return base_verifier.verify_cycle_publishable(CYCLE_ID_1, now_utc=T0)

    def _run_with(env: Any, expected: str) -> None:
        gate = S9PublicationGate(lambda _cid, *, now_utc=None: env)
        with pytest.raises(S9PublicationGateError, match=f"^{expected}$"):
            gate.prepare_publication_intent(CYCLE_ID_1, now_utc=T0)

    _run_with(["not-a-mapping"], "S9_ENVELOPE_MALFORMED")

    missing = _base()
    missing.pop("recovery_identity_id")
    _run_with(missing, "S9_ENVELOPE_MALFORMED")

    extra = _base()
    extra["unexpected_field"] = True
    _run_with(extra, "S9_ENVELOPE_MALFORMED")

    empty_cards = _base()
    empty_cards["production_card_ids"] = []
    _run_with(empty_cards, "S9_NO_PRODUCTION_CARDS")

    str_cards = _base()
    str_cards["production_card_ids"] = CARD_BTC
    _run_with(str_cards, "S9_ENVELOPE_MALFORMED")

    bad_lpub = _base()
    bad_lpub["logical_publication_id"] = _hex("wrong-lpub")
    _run_with(bad_lpub, "S9_LOGICAL_PUBLICATION_BINDING_MISMATCH")

    bad_scope = _base()
    bad_scope["dedup_scope"] = "GLOBAL_CROSS_DB"
    _run_with(bad_scope, "S9_FLAGS_INCONSISTENT")

    wired_true = _base()
    wired_true["external_delivery_wired"] = True
    _run_with(wired_true, "S9_EXTERNAL_DELIVERY_FLAG_INVALID")

    cross_db_true = _base()
    cross_db_true["cross_database_atomicity_claimed"] = True
    _run_with(cross_db_true, "S9_CROSS_DB_ATOMICITY_CLAIM_FORBIDDEN")


def test_malformed_or_denied_final_publication_approval_fails_closed():
    base_verifier = SyntheticCyclePublishabilityVerifier()

    def _base() -> dict[str, Any]:
        return base_verifier.verify_cycle_publishable(CYCLE_ID_1, now_utc=T0)

    def _run_with(mutator, expected: str) -> None:
        env = _base()
        mutator(env)
        gate = S9PublicationGate(lambda _cid, *, now_utc=None: env)
        with pytest.raises(S9PublicationGateError, match=f"^{expected}$"):
            gate.prepare_publication_intent(CYCLE_ID_1, now_utc=T0)

    _run_with(lambda e: e["final_publication_approval"].__setitem__("schema", "BAD"), "S9_APPROVAL_MALFORMED")
    _run_with(lambda e: e["final_publication_approval"].__setitem__("approved", False), "S9_APPROVAL_NOT_APPROVED")
    _run_with(lambda e: e["final_publication_approval"].__setitem__("approved", 1), "S9_APPROVAL_MALFORMED")
    _run_with(lambda e: e["final_publication_approval"].__setitem__("error_code", "X"), "S9_APPROVAL_INCONSISTENT")
    _run_with(lambda e: e["final_publication_approval"].__setitem__("classification", "APPROVAL_REVOKED"), "S9_APPROVAL_REVOKED")
    _run_with(lambda e: e["final_publication_approval"].__setitem__("classification", "APPROVAL_EXPIRED"), "S9_APPROVAL_EXPIRED")
    _run_with(lambda e: e["final_publication_approval"].__setitem__("classification", "UNAUTHORIZED_STORAGE_DRIFT"), "S9_APPROVAL_DRIFT_OR_UNAPPROVED")
    _run_with(lambda e: e["final_publication_approval"].__setitem__("approval_raw_sha256", None), "S9_APPROVAL_BINDING_INCONSISTENT")
    _run_with(
        lambda e: e["final_publication_approval"].__setitem__(
            "checked_at_utc", (T0 - timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
        ),
        "S9_STALE_APPROVAL_CHECK_TIMESTAMP",
    )
    _run_with(
        lambda e: e["final_publication_approval"].__setitem__(
            "deferred_next_generation", {"selection_id": "s", "generation": 2, "selection_canonical_sha256": _hex("x"), "approval_id": None}
        ),
        "S9_APPROVAL_INCONSISTENT",
    )
    _run_with(
        lambda e: (
            e["final_publication_approval"].__setitem__("classification", "NEXT_GENERATION_PENDING"),
            e["final_publication_approval"].__setitem__("deferred_next_generation", None),
        ),
        "S9_APPROVAL_INCONSISTENT",
    )


def test_mismatched_cycle_and_card_identities_rejected():
    verifier = SyntheticCyclePublishabilityVerifier(cycle_id=CYCLE_ID_2)
    gate_mismatch = S9PublicationGate(verifier)
    with pytest.raises(S9PublicationGateError, match="^S9_CYCLE_IDENTITY_MISMATCH$"):
        gate_mismatch.prepare_publication_intent(CYCLE_ID_1, now_utc=T0)

    v_fpa_mismatch = SyntheticCyclePublishabilityVerifier(cycle_id=CYCLE_ID_1)
    env = v_fpa_mismatch.verify_cycle_publishable(CYCLE_ID_1, now_utc=T0)
    env["final_publication_approval"]["cycle_id"] = CYCLE_ID_2
    with pytest.raises(S9PublicationGateError, match="^S9_CYCLE_IDENTITY_MISMATCH$"):
        S9PublicationGate(
            SyntheticCyclePublishabilityVerifier(envelope_override=env)
        ).prepare_publication_intent(CYCLE_ID_1, now_utc=T0)

    v_ok = SyntheticCyclePublishabilityVerifier(production_card_ids=(CARD_BTC,))
    gate_ok = S9PublicationGate(v_ok)
    with pytest.raises(S9PublicationGateError, match="^S9_CARD_NOT_IN_PRODUCTION_IDS$"):
        gate_ok.prepare_publication_intent(CYCLE_ID_1, card_id=CARD_ETH, now_utc=T0)
    with pytest.raises(S9PublicationGateError, match="^S9_CARD_BINDING_MISMATCH$"):
        gate_ok.prepare_publication_intent(
            CYCLE_ID_1, card_id=CARD_BTC, card={"card_id": CARD_ETH}, now_utc=T0
        )
    with pytest.raises(S9PublicationGateError, match="^S9_INVALID_CYCLE_ID$"):
        gate_ok.prepare_publication_intent("not-a-hex-cycle", now_utc=T0)
    with pytest.raises(S9PublicationGateError, match="^S9_INVALID_CARD_ID$"):
        gate_ok.prepare_publication_intent(CYCLE_ID_1, card_id="bad-card", now_utc=T0)


def test_duplicate_and_shadow_ids_rejected():
    dup_verifier = SyntheticCyclePublishabilityVerifier()
    dup_env = dup_verifier.verify_cycle_publishable(CYCLE_ID_1, now_utc=T0)
    dup_env["production_card_ids"] = [CARD_BTC, CARD_BTC]
    with pytest.raises(S9PublicationGateError, match="^S9_DUPLICATE_PRODUCTION_CARD_ID$"):
        S9PublicationGate(
            SyntheticCyclePublishabilityVerifier(envelope_override=dup_env)
        ).prepare_publication_intent(CYCLE_ID_1, now_utc=T0)

    shadow_str_env = dup_verifier.verify_cycle_publishable(CYCLE_ID_1, now_utc=T0)
    shadow_str_env["production_card_ids"] = [CARD_BTC, "shadow-card-001"]
    with pytest.raises(S9PublicationGateError, match="^S9_SHADOW_CARD_FORBIDDEN$"):
        S9PublicationGate(
            SyntheticCyclePublishabilityVerifier(envelope_override=shadow_str_env)
        ).prepare_publication_intent(CYCLE_ID_1, now_utc=T0)

    shadow_hex_verifier = SyntheticCyclePublishabilityVerifier(
        production_card_ids=(CARD_BTC, CARD_SHADOW)
    )
    with pytest.raises(S9PublicationGateError, match="^S9_SHADOW_CARD_FORBIDDEN$"):
        S9PublicationGate(shadow_hex_verifier).prepare_publication_intent(
            CYCLE_ID_1, known_shadow_card_ids=(CARD_SHADOW,), now_utc=T0
        )

    ok_gate = S9PublicationGate(SyntheticCyclePublishabilityVerifier())
    for bad_card in (
        {"card_id": CARD_BTC, "journal_lane": "SHADOW"},
        {"card_id": CARD_BTC, "observation_mode": "SHADOW_OBSERVATION"},
        {"card_id": CARD_BTC, "governance_ceiling": "SHADOW_ONLY"},
        {"card_id": CARD_BTC, "market_status": "SHADOW_EVAL_ERROR"},
    ):
        with pytest.raises(S9PublicationGateError, match="^S9_SHADOW_CARD_FORBIDDEN$"):
            ok_gate.prepare_publication_intent(
                CYCLE_ID_1, card_id=CARD_BTC, card=bad_card, now_utc=T0
            )


def test_fresh_recheck_evolves_safely_and_rejects_revoke_expire_drift_and_stale_intent():
    verifier = SyntheticCyclePublishabilityVerifier()
    gate = S9PublicationGate(verifier)
    intent = gate.prepare_publication_intent(CYCLE_ID_1, card_id=CARD_BTC, now_utc=T0)

    # Fresh recheck succeeds and invokes verifier again; intent_digest stays pinned.
    t1 = T0 + timedelta(seconds=30)
    verifier.classification = "NEXT_GENERATION_PENDING"
    verifier.deferred_next_generation = {
        "selection_id": "sel_next",
        "generation": 2,
        "selection_canonical_sha256": _hex("sel-next"),
        "approval_id": None,
    }
    rechecked = gate.recheck_publication_intent(intent, expected_card_id=CARD_BTC, now_utc=t1)
    assert len(verifier.calls) == 2
    assert rechecked.intent_digest == intent.intent_digest
    assert rechecked.checked_at_utc == "2026-11-29T02:00:30Z"
    _assert_no_authority_flags(rechecked)

    # Revocation on subsequent recheck fails closed (cached intent grants zero authority).
    verifier.raise_exc = _SyntheticCodedError("APPROVAL_REVOKED_OR_INVALID")
    with pytest.raises(S9PublicationGateError, match="^S9_APPROVAL_REVOKED$"):
        gate.recheck_publication_intent(intent, now_utc=t1 + timedelta(seconds=1))

    # Expiry on subsequent recheck fails closed.
    verifier.raise_exc = _SyntheticCodedError("APPROVAL_EXPIRED_OR_NOT_YET_VALID")
    with pytest.raises(S9PublicationGateError, match="^S9_APPROVAL_EXPIRED$"):
        gate.recheck_publication_intent(intent, now_utc=t1 + timedelta(seconds=2))

    # Storage drift on subsequent recheck fails closed.
    verifier.raise_exc = _SyntheticCodedError("APPROVAL_ARTIFACT_HASH_MISMATCH")
    with pytest.raises(S9PublicationGateError, match="^S9_APPROVAL_DRIFT_OR_UNAPPROVED$"):
        gate.recheck_publication_intent(intent, now_utc=t1 + timedelta(seconds=3))

    # Stale intent past max_intent_age_seconds fails closed BEFORE trusting cached intent.
    verifier.raise_exc = None
    with pytest.raises(S9PublicationGateError, match="^S9_STALE_INTENT$"):
        gate.recheck_publication_intent(
            intent,
            now_utc=T0 + timedelta(seconds=DEFAULT_MAX_INTENT_AGE_SECONDS + 1),
        )
    with pytest.raises(S9PublicationGateError, match="^S9_STALE_INTENT$"):
        gate.recheck_publication_intent(
            intent,
            now_utc=T0 + timedelta(seconds=11),
            max_intent_age_seconds=10,
        )
    with pytest.raises(S9PublicationGateError, match="^S9_CLOCK_REGRESSION$"):
        gate.recheck_publication_intent(intent, now_utc=T0 - timedelta(seconds=1))


@pytest.mark.parametrize(
    "mutation",
    [
        {"status": "CYCLE_RECOVERED_COMPLETED"},
        {"cycle_receipt_id": RECEIPT_ID_2},
        {"recovery_identity_id": RECOVERY_ID_2},
        {"production_card_ids": [CARD_BTC]},
        {"selection_canonical_sha256": _hex("sel-changed")},
        {"approval_id": "appr_synthetic_v2"},
        {"approval_raw_sha256": _hex("appr-raw-v2")},
    ],
)
def test_recheck_rejects_any_pinned_identity_change(mutation):
    verifier = SyntheticCyclePublishabilityVerifier()
    gate = S9PublicationGate(verifier)
    intent = gate.prepare_publication_intent(CYCLE_ID_1, card_id=CARD_BTC, now_utc=T0)

    for key, val in mutation.items():
        setattr(verifier, key, val)

    with pytest.raises(S9PublicationGateError, match="^S9_PINNED_IDENTITY_CHANGED$"):
        gate.recheck_publication_intent(intent, now_utc=T0 + timedelta(seconds=5))


def test_recheck_callback_simulates_pre_token_then_pre_claim_revocation():
    now_box = [T0]
    verifier = SyntheticCyclePublishabilityVerifier()
    gate = S9PublicationGate(verifier, clock_utc=lambda: now_box[0])
    intent = gate.prepare_publication_intent(CYCLE_ID_1, card_id=CARD_BTC)
    revalidate = gate.make_recheck_callback(intent, expected_card_id=CARD_BTC)

    # Pre-token check passes.
    now_box[0] = T0 + timedelta(seconds=5)
    first = revalidate()
    assert first.intent_digest == intent.intent_digest

    # Approval revoked after token request, before outbox claim.
    now_box[0] = T0 + timedelta(seconds=10)
    verifier.raise_exc = _SyntheticCodedError("APPROVAL_REVOKED_OR_INVALID")
    with pytest.raises(S9PublicationGateError, match="^S9_APPROVAL_REVOKED$"):
        revalidate()


def test_determinism_zero_side_effects_and_dual_identity_dedup_preservation(tmp_path):
    verifier = SyntheticCyclePublishabilityVerifier()
    gate = S9PublicationGate(verifier)

    intent_a = gate.prepare_publication_intent(CYCLE_ID_1, card_id=CARD_BTC, now_utc=T0)
    intent_b = gate.prepare_publication_intent(CYCLE_ID_1, card_id=CARD_BTC, now_utc=T0)
    assert intent_a == intent_b
    assert json.dumps(intent_a.to_dict(), sort_keys=True) == json.dumps(
        intent_b.to_dict(), sort_keys=True
    )
    # Zero SQLite files or temp writes created anywhere.
    assert list(tmp_path.iterdir()) == []

    # Same historical BTC card appearing in Cycle 1 and Cycle 2 retains identical DeliveryKey
    # and provider_uuid while carrying distinct logical_publication_id per cycle.
    dual_1 = build_dual_delivery_identity(
        intent_a, card_id=CARD_BTC, receive_id=RECEIVE_ID, card_digest=CARD_DIGEST_BTC
    )
    verifier_c2 = SyntheticCyclePublishabilityVerifier(
        cycle_id=CYCLE_ID_2,
        cycle_receipt_id=RECEIPT_ID_2,
        recovery_identity_id=RECOVERY_ID_2,
        production_card_ids=(CARD_BTC,),
    )
    intent_c2 = S9PublicationGate(verifier_c2).prepare_publication_intent(
        CYCLE_ID_2, card_id=CARD_BTC, now_utc=T0
    )
    dual_2 = build_dual_delivery_identity(
        intent_c2, card_id=CARD_BTC, receive_id=RECEIVE_ID, card_digest=CARD_DIGEST_BTC
    )

    assert isinstance(dual_1, S9DualDeliveryIdentity)
    assert dual_1.schema == S9_DUAL_DELIVERY_IDENTITY_SCHEMA
    assert dual_1.delivery_key_schema_unchanged is True
    assert dual_1.logical_publication_id_replaces_delivery_key is False
    assert dual_1.allows_historical_card_resend_across_cycles is False
    assert dual_1.send_authority_granted is False
    assert dual_1.durable_claim_acquired is False
    assert dual_1.cross_database_atomicity_claimed is False
    expected_key = DeliveryKey(CARD_BTC, RECEIVE_ID, CARD_DIGEST_BTC)
    assert dual_1.delivery_key == expected_key
    assert dual_2.delivery_key == expected_key
    assert dual_1.provider_uuid == dual_2.provider_uuid == expected_key.provider_uuid()
    assert dual_1.logical_publication_id != dual_2.logical_publication_id

    # Two distinct cards in the same cycle share logical_publication_id but stay distinct keys.
    intent_cycle = gate.prepare_publication_intent(CYCLE_ID_1, now_utc=T0)
    dual_btc = build_dual_delivery_identity(
        intent_cycle, card_id=CARD_BTC, receive_id=RECEIVE_ID, card_digest=CARD_DIGEST_BTC
    )
    dual_eth = build_dual_delivery_identity(
        intent_cycle, card_id=CARD_ETH, receive_id=RECEIVE_ID, card_digest=CARD_DIGEST_ETH
    )
    assert dual_btc.logical_publication_id == dual_eth.logical_publication_id
    assert dual_btc.delivery_key != dual_eth.delivery_key
    assert dual_btc.provider_uuid != dual_eth.provider_uuid
