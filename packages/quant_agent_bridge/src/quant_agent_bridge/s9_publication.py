"""Bridge publication gate and trusted read-only S9 verifier adapter.

Provides:
- `S9PublicationGate`: fail-closed verifier wrapper, non-authoritative dry-run
  `S9PublicationIntent` preparation, mandatory fresh rechecks, and dual-identity
  pairing with unchanged `DeliveryKey(card_id, receive_id, card_digest)`.
- `TrustedS9ReadOnlyVerifier` / `build_readonly_s9_gate`: zero-write, read-only
  reconstruction of `SelectionManager` + `StrategyRuntime.for_readonly_verification`
  from owner-protected local binding paths across the Radar -> quant-bridge boundary.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from .facade import BridgeError
from .outbox import DeliveryKey

S9_PUBLICATION_INTENT_SCHEMA = "QUANT_BRIDGE_S9_PUBLICATION_INTENT_V1"
S9_PUBLICATION_INTENT_MODE = "DRY_RUN_PRE_VISIBILITY_INTENT_ONLY"
S9_DUAL_DELIVERY_IDENTITY_SCHEMA = "QUANT_BRIDGE_S9_DUAL_DELIVERY_IDENTITY_V1"
S9_CYCLE_PUBLICATION_SCHEMA = "QUANT_S9_CYCLE_PUBLICATION_V1"
S9_FINAL_PUBLICATION_GUARD_SCHEMA = "QUANT_S9_FINAL_PUBLICATION_APPROVAL_V1"
S9_DEDUP_SCOPE_IN_PROCESS = "IN_PROCESS_LOGICAL_CANDIDATE_ID_ONLY_NO_EXTERNAL_DELIVERY"

S9_PUBLISHABLE_CYCLE_STATUSES: frozenset[str] = frozenset(
    {"CYCLE_COMPLETED", "CYCLE_RECOVERED_COMPLETED"}
)
S9_NON_PUBLISHABLE_CYCLE_STATUSES: frozenset[str] = frozenset(
    {
        "CYCLE_STARTED",
        "STEP_COMMITTED",
        "CYCLE_PARTIAL_HALTED",
        "CYCLE_PUBLICATION_BLOCKED",
        "CYCLE_ABORTED_PRE_COMMIT",
        "CYCLE_RECOVERY_HALTED",
    }
)
S9_ALLOWED_APPROVAL_CLASSIFICATIONS: frozenset[str] = frozenset(
    {"UNCHANGED", "NEXT_GENERATION_PENDING"}
)
S9_DENIED_APPROVAL_CLASSIFICATIONS: frozenset[str] = frozenset(
    {
        "APPROVAL_REVOKED",
        "APPROVAL_EXPIRED",
        "UNAUTHORIZED_STORAGE_DRIFT",
        "STORAGE_CORRUPTION",
        "TRANSIENT_FAILURE",
    }
)
S9_VERIFY_ENVELOPE_KEYS: frozenset[str] = frozenset(
    {
        "cycle_id",
        "status",
        "cycle_receipt_id",
        "logical_publication_id",
        "recovery_identity_id",
        "production_card_ids",
        "final_publication_approval",
        "dedup_scope",
        "external_delivery_wired",
        "cross_database_atomicity_claimed",
    }
)
S9_FINAL_APPROVAL_KEYS: frozenset[str] = frozenset(
    {
        "schema",
        "approved",
        "classification",
        "error_code",
        "error_detail",
        "cycle_id",
        "selection_canonical_sha256",
        "approval_id",
        "approval_raw_sha256",
        "checked_at_utc",
        "deferred_next_generation",
    }
)
S9_DEFERRED_NEXT_GEN_KEYS: frozenset[str] = frozenset(
    {"selection_id", "generation", "selection_canonical_sha256", "approval_id"}
)

SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
IDENTIFIER_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
RECEIVE_ID_RE = re.compile(r"\A[A-Za-z0-9_.:-]{1,200}\Z")
SAFE_CODE_RE = re.compile(r"\A[A-Z0-9_]{1,64}\Z")

DEFAULT_MAX_INTENT_AGE_SECONDS = 300
MAX_INTENT_AGE_SECONDS = 300

SHADOW_CARD_LANES: frozenset[str] = frozenset({"SHADOW"})
SHADOW_OBSERVATION_MODES: frozenset[str] = frozenset({"SHADOW_OBSERVATION"})
SHADOW_GOVERNANCE_CEILINGS: frozenset[str] = frozenset({"SHADOW_ONLY"})
SHADOW_MARKET_STATUSES: frozenset[str] = frozenset({"SHADOW_EVAL_ERROR"})

_REVOKED_ERROR_CODES: frozenset[str] = frozenset(
    {"APPROVAL_REVOKED_OR_INVALID", "APPROVAL_FILE_MISSING_MID_CYCLE", "APPROVAL_REVOKED"}
)
_EXPIRED_ERROR_CODES: frozenset[str] = frozenset(
    {"APPROVAL_EXPIRED_OR_NOT_YET_VALID", "APPROVAL_EXPIRED"}
)
_DRIFT_OR_UNAPPROVED_ERROR_CODES: frozenset[str] = frozenset(
    {
        "APPROVAL_ARTIFACT_HASH_MISMATCH",
        "APPROVAL_SELECTION_RAW_HASH_MISMATCH",
        "APPROVAL_SELECTION_CANONICAL_HASH_MISMATCH",
        "UNAUTHORIZED_STORAGE_DRIFT",
        "FINAL_PUBLICATION_APPROVAL_MISSING",
        "APPROVAL_REQUIRED_FOR_EXPLICIT_SELECTION",
        "UNAPPROVED_SELECTION_GENUINE_FORBIDDEN",
        "FINAL_PUBLICATION_APPROVAL_DENIED",
    }
)


class S9PublicationGateError(BridgeError):
    """Fail-closed bridge gate error preserving exact error code without secrets."""

    def __init__(self, code: str, *, reason: str = "") -> None:
        super().__init__(code)
        self.reason = reason


@runtime_checkable
class CyclePublishabilityVerifier(Protocol):
    """Narrow trusted in-process interface matching S9 StrategyRuntime."""

    def verify_cycle_publishable(
        self, cycle_id: str, *, now_utc: datetime | None = None
    ) -> Mapping[str, Any]:
        """Verify cycle completion, approval state, and pinned identities."""
        ...


VerifyCyclePublishableFn = Callable[..., Mapping[str, Any]]


def _canonical_sha256(value: object) -> str:
    encoded = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _is_sha256(value: object) -> bool:
    return type(value) is str and SHA256_RE.fullmatch(value) is not None


def _require_sha256(value: object, error_code: str) -> str:
    if not _is_sha256(value):
        raise S9PublicationGateError(error_code)
    assert type(value) is str
    return value


def _require_utc_datetime(value: object, *, error_code: str = "S9_INVALID_ARGUMENT") -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise S9PublicationGateError(error_code)
    return value.astimezone(UTC)


def _sample_clock_utc(clock_utc: Callable[[], datetime]) -> datetime:
    try:
        sampled = clock_utc()
    except Exception as exc:  # noqa: BLE001 — fail closed without leaking clock internals
        raise S9PublicationGateError("S9_CLOCK_INVALID", reason=type(exc).__name__) from None
    return _require_utc_datetime(sampled, error_code="S9_CLOCK_INVALID")


def _parse_utc_iso8601(value: object) -> datetime:
    if type(value) is not str or not value:
        raise S9PublicationGateError("S9_APPROVAL_TIMESTAMP_INVALID")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise S9PublicationGateError("S9_APPROVAL_TIMESTAMP_INVALID") from None
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise S9PublicationGateError("S9_APPROVAL_TIMESTAMP_INVALID")
    return parsed.astimezone(UTC)


def _format_utc_iso8601(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def compute_expected_logical_publication_id(
    cycle_id: str, production_card_ids: Sequence[str]
) -> str:
    """Compute S9 canonical logical_publication_id from cycle_id and card IDs."""
    _require_sha256(cycle_id, "S9_INVALID_CYCLE_ID")
    if isinstance(production_card_ids, (str, bytes, bytearray, Mapping)) or not isinstance(
        production_card_ids, Sequence
    ):
        raise S9PublicationGateError("S9_ENVELOPE_MALFORMED")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in production_card_ids:
        cid = _require_sha256(item, "S9_ENVELOPE_MALFORMED")
        if cid in seen:
            raise S9PublicationGateError("S9_DUPLICATE_PRODUCTION_CARD_ID")
        seen.add(cid)
        normalized.append(cid)
    return _canonical_sha256([S9_CYCLE_PUBLICATION_SCHEMA, cycle_id, normalized])


def _compute_intent_digest(
    *,
    cycle_id: str,
    cycle_status: str,
    cycle_receipt_id: str,
    logical_publication_id: str,
    recovery_identity_id: str,
    production_card_ids: tuple[str, ...],
    target_card_id: str | None,
    selection_canonical_sha256: str,
    approval_id: str | None,
    approval_raw_sha256: str | None,
) -> str:
    return _canonical_sha256(
        [
            S9_PUBLICATION_INTENT_SCHEMA,
            S9_PUBLICATION_INTENT_MODE,
            cycle_id,
            cycle_status,
            cycle_receipt_id,
            logical_publication_id,
            recovery_identity_id,
            list(production_card_ids),
            target_card_id,
            selection_canonical_sha256,
            approval_id,
            approval_raw_sha256,
        ]
    )


def _normalize_shadow_ids(known_shadow_card_ids: Collection[str] | None) -> frozenset[str]:
    if known_shadow_card_ids is None:
        return frozenset()
    if isinstance(known_shadow_card_ids, (str, bytes, bytearray, Mapping)) or not isinstance(
        known_shadow_card_ids, Collection
    ):
        raise S9PublicationGateError("S9_INVALID_SHADOW_CARD_IDS")
    shadow_ids: set[str] = set()
    for item in known_shadow_card_ids:
        shadow_ids.add(_require_sha256(item, "S9_INVALID_SHADOW_CARD_IDS"))
    return frozenset(shadow_ids)


def _validate_card_payload(
    card: Mapping[str, Any],
    *,
    expected_card_id: str | None,
    production_card_ids: tuple[str, ...],
    shadow_set: frozenset[str],
) -> None:
    if not isinstance(card, Mapping):
        raise S9PublicationGateError("S9_CARD_BINDING_MISMATCH")
    if (
        card.get("journal_lane") in SHADOW_CARD_LANES
        or card.get("observation_mode") in SHADOW_OBSERVATION_MODES
        or card.get("governance_ceiling") in SHADOW_GOVERNANCE_CEILINGS
        or card.get("market_status") in SHADOW_MARKET_STATUSES
    ):
        raise S9PublicationGateError("S9_SHADOW_CARD_FORBIDDEN")
    cid = _require_sha256(card.get("card_id"), "S9_CARD_BINDING_MISMATCH")
    if cid in shadow_set:
        raise S9PublicationGateError("S9_SHADOW_CARD_FORBIDDEN")
    if expected_card_id is not None and not hmac.compare_digest(cid, expected_card_id):
        raise S9PublicationGateError("S9_CARD_BINDING_MISMATCH")
    if cid not in production_card_ids:
        raise S9PublicationGateError("S9_CARD_NOT_IN_PRODUCTION_IDS")


def _validate_deferred_next_generation(value: object, *, classification: str) -> None:
    if classification == "UNCHANGED":
        if value is not None:
            raise S9PublicationGateError("S9_APPROVAL_INCONSISTENT")
        return
    if not isinstance(value, Mapping) or set(value.keys()) != S9_DEFERRED_NEXT_GEN_KEYS:
        raise S9PublicationGateError("S9_APPROVAL_INCONSISTENT")
    sel_id = value["selection_id"]
    gen = value["generation"]
    sel_sha = value["selection_canonical_sha256"]
    appr_id = value["approval_id"]
    if type(sel_id) is not str or IDENTIFIER_RE.fullmatch(sel_id) is None:
        raise S9PublicationGateError("S9_APPROVAL_INCONSISTENT")
    if type(gen) is not int or gen < 1:
        raise S9PublicationGateError("S9_APPROVAL_INCONSISTENT")
    if not _is_sha256(sel_sha):
        raise S9PublicationGateError("S9_APPROVAL_INCONSISTENT")
    if appr_id is not None and (
        type(appr_id) is not str or IDENTIFIER_RE.fullmatch(appr_id) is None
    ):
        raise S9PublicationGateError("S9_APPROVAL_INCONSISTENT")


@dataclass(frozen=True, slots=True)
class S9PublicationIntent:
    """Deterministic, non-authoritative dry-run pre-visibility intent."""

    schema: str
    mode: str
    cycle_id: str
    cycle_status: str
    cycle_receipt_id: str
    logical_publication_id: str
    recovery_identity_id: str
    production_card_ids: tuple[str, ...]
    target_card_id: str | None
    selection_canonical_sha256: str
    approval_id: str | None
    approval_raw_sha256: str | None
    approval_classification: str
    checked_at_utc: str
    intent_digest: str
    dedup_scope: str = S9_DEDUP_SCOPE_IN_PROCESS
    send_authority_granted: bool = False
    durable_claim_acquired: bool = False
    external_delivery_wired: bool = False
    cross_database_atomicity_claimed: bool = False
    cached_intent_is_approval: bool = False
    verifier_authenticity_claimed: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return a fresh plain dictionary representation."""
        return {
            "schema": self.schema,
            "mode": self.mode,
            "cycle_id": self.cycle_id,
            "cycle_status": self.cycle_status,
            "cycle_receipt_id": self.cycle_receipt_id,
            "logical_publication_id": self.logical_publication_id,
            "recovery_identity_id": self.recovery_identity_id,
            "production_card_ids": list(self.production_card_ids),
            "target_card_id": self.target_card_id,
            "selection_canonical_sha256": self.selection_canonical_sha256,
            "approval_id": self.approval_id,
            "approval_raw_sha256": self.approval_raw_sha256,
            "approval_classification": self.approval_classification,
            "checked_at_utc": self.checked_at_utc,
            "intent_digest": self.intent_digest,
            "dedup_scope": self.dedup_scope,
            "send_authority_granted": self.send_authority_granted,
            "durable_claim_acquired": self.durable_claim_acquired,
            "external_delivery_wired": self.external_delivery_wired,
            "cross_database_atomicity_claimed": self.cross_database_atomicity_claimed,
            "cached_intent_is_approval": self.cached_intent_is_approval,
            "verifier_authenticity_claimed": self.verifier_authenticity_claimed,
        }


@dataclass(frozen=True, slots=True)
class S9DualDeliveryIdentity:
    """Dual identity pairing S9 logical cycle IDs with unchanged DeliveryKey."""

    schema: str
    cycle_id: str
    cycle_receipt_id: str
    logical_publication_id: str
    recovery_identity_id: str
    card_id: str
    receive_id: str
    card_digest: str
    delivery_key: DeliveryKey
    provider_uuid: str
    delivery_key_schema_unchanged: bool = True
    logical_publication_id_replaces_delivery_key: bool = False
    allows_historical_card_resend_across_cycles: bool = False
    send_authority_granted: bool = False
    durable_claim_acquired: bool = False
    cross_database_atomicity_claimed: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return a fresh JSON-serializable dictionary representation."""
        return {
            "schema": self.schema,
            "cycle_id": self.cycle_id,
            "cycle_receipt_id": self.cycle_receipt_id,
            "logical_publication_id": self.logical_publication_id,
            "recovery_identity_id": self.recovery_identity_id,
            "card_id": self.card_id,
            "receive_id": self.receive_id,
            "card_digest": self.card_digest,
            "delivery_key": {
                "card_id": self.delivery_key.card_id,
                "receive_id": self.delivery_key.receive_id,
                "card_digest": self.delivery_key.card_digest,
            },
            "provider_uuid": self.provider_uuid,
            "delivery_key_schema_unchanged": self.delivery_key_schema_unchanged,
            "logical_publication_id_replaces_delivery_key": (
                self.logical_publication_id_replaces_delivery_key
            ),
            "allows_historical_card_resend_across_cycles": (
                self.allows_historical_card_resend_across_cycles
            ),
            "send_authority_granted": self.send_authority_granted,
            "durable_claim_acquired": self.durable_claim_acquired,
            "cross_database_atomicity_claimed": self.cross_database_atomicity_claimed,
        }


class S9PublicationGate:
    """Fail-closed pre-visibility adapter around S9 verify_cycle_publishable."""

    def __init__(
        self,
        verifier: CyclePublishabilityVerifier | VerifyCyclePublishableFn,
        *,
        clock_utc: Callable[[], datetime] | None = None,
        require_explicit_approval: bool = True,
    ) -> None:
        if isinstance(
            verifier, (Mapping, type, str, bytes, bytearray, bool, int, float, list, tuple, set)
        ):
            raise S9PublicationGateError("S9_VERIFIER_INVALID")
        method = getattr(verifier, "verify_cycle_publishable", None)
        if method is not None and callable(method) and not isinstance(method, type):
            verify_fn: VerifyCyclePublishableFn = method
        elif callable(verifier) and not isinstance(verifier, type):
            verify_fn = verifier
        else:
            raise S9PublicationGateError("S9_VERIFIER_INVALID")

        if clock_utc is not None and (
            not callable(clock_utc) or isinstance(clock_utc, (type, Mapping))
        ):
            raise S9PublicationGateError("S9_CLOCK_INVALID")
        if type(require_explicit_approval) is not bool:
            raise S9PublicationGateError("S9_INVALID_ARGUMENT")

        self._verifier_obj = verifier
        self._verify_fn = verify_fn
        self._clock_utc = clock_utc
        self._require_explicit_approval = require_explicit_approval

    def _resolve_now_utc(self, now_utc: datetime | None) -> datetime:
        if now_utc is not None:
            return _require_utc_datetime(now_utc, error_code="S9_INVALID_ARGUMENT")
        if self._clock_utc is not None:
            return _sample_clock_utc(self._clock_utc)
        return datetime.now(UTC)

    @staticmethod
    def _map_verifier_exception(exc: Exception) -> S9PublicationGateError:
        raw_code = getattr(exc, "code", None)
        safe_reason = (
            raw_code
            if type(raw_code) is str and SAFE_CODE_RE.fullmatch(raw_code)
            else type(exc).__name__
        )
        if raw_code == "CYCLE_NOT_PUBLISHABLE":
            return S9PublicationGateError("S9_CYCLE_NOT_PUBLISHABLE", reason=safe_reason)
        if raw_code in _REVOKED_ERROR_CODES:
            return S9PublicationGateError("S9_APPROVAL_REVOKED", reason=safe_reason)
        if raw_code in _EXPIRED_ERROR_CODES:
            return S9PublicationGateError("S9_APPROVAL_EXPIRED", reason=safe_reason)
        if raw_code in _DRIFT_OR_UNAPPROVED_ERROR_CODES:
            return S9PublicationGateError("S9_APPROVAL_DRIFT_OR_UNAPPROVED", reason=safe_reason)
        return S9PublicationGateError("S9_VERIFIER_ERROR", reason=safe_reason)

    def _invoke_verifier(self, cycle_id: str, now_utc: datetime) -> Mapping[str, Any]:
        try:
            return self._verify_fn(cycle_id, now_utc=now_utc)
        except S9PublicationGateError:
            raise
        except Exception as exc:  # noqa: BLE001 — fail closed on any untrusted/external error
            raise self._map_verifier_exception(exc) from None

    def resolve_current_cycle_id(self) -> str:
        """Resolve the latest publishable cycle_id from a trusted verifier, failing closed on any unresolved cycle."""
        resolver = getattr(self._verifier_obj, "resolve_latest_publishable_cycle_id", None)
        if resolver is None or not callable(resolver) or isinstance(resolver, type):
            raise S9PublicationGateError("S9_CYCLE_ID_REQUIRED")
        try:
            cycle_id = resolver()
        except S9PublicationGateError:
            raise
        except Exception as exc:  # noqa: BLE001 — fail closed without leaking internals
            raise self._map_verifier_exception(exc) from None
        return _require_sha256(cycle_id, "S9_INVALID_CYCLE_ID")

    def verify_delivery_target(
        self,
        *,
        receive_id: str,
        feishu_config_sha256: str | None = None,
        intent: S9PublicationIntent | None = None,
        now_utc: datetime | None = None,
    ) -> Mapping[str, str] | None:
        """Verify delivery destination and Feishu config digest directly against Owner-protected approval on disk."""
        if type(receive_id) is not str or RECEIVE_ID_RE.fullmatch(receive_id) is None:
            raise S9PublicationGateError("S9_INVALID_DESTINATION")
        if feishu_config_sha256 is not None:
            _require_sha256(feishu_config_sha256, "S9_FEISHU_CONFIG_MISMATCH")
        if intent is not None:
            self._validate_intent_integrity(intent)
        effective_now = self._resolve_now_utc(now_utc)

        target_verifier = getattr(self._verifier_obj, "verify_delivery_target", None)
        if target_verifier is not None and callable(target_verifier) and not isinstance(target_verifier, type):
            try:
                return target_verifier(
                    receive_id=receive_id,
                    feishu_config_sha256=feishu_config_sha256,
                    intent=intent,
                    now_utc=effective_now,
                )
            except S9PublicationGateError:
                raise
            except Exception as exc:  # noqa: BLE001 — fail closed
                raise self._map_verifier_exception(exc) from None

        sel_mgr = getattr(self._verifier_obj, "selection_manager", None)
        if sel_mgr is not None and getattr(sel_mgr, "_approval_path", None) is not None:
            return _verify_delivery_target_from_paths(
                approval_path=sel_mgr._approval_path,
                feishu_config_path=getattr(sel_mgr, "_feishu_config_path", None),
                expected_uid=getattr(sel_mgr, "_expected_uid", None),
                require_owner_only_mode=bool(getattr(sel_mgr, "_require_owner_only_mode", True)),
                receive_id=receive_id,
                feishu_config_sha256=feishu_config_sha256,
                intent=intent,
                now_utc=effective_now,
            )
        return None

    def _validate_approval_block(
        self, fpa: object, *, cycle_id: str, effective_now: datetime
    ) -> tuple[str, str | None, str | None, str, str]:
        if not isinstance(fpa, Mapping) or set(fpa.keys()) != S9_FINAL_APPROVAL_KEYS:
            raise S9PublicationGateError("S9_APPROVAL_MALFORMED")
        if fpa["schema"] != S9_FINAL_PUBLICATION_GUARD_SCHEMA:
            raise S9PublicationGateError("S9_APPROVAL_MALFORMED")
        fpa_cycle_id = _require_sha256(fpa["cycle_id"], "S9_APPROVAL_MALFORMED")
        if not hmac.compare_digest(fpa_cycle_id, cycle_id):
            raise S9PublicationGateError("S9_CYCLE_IDENTITY_MISMATCH")

        classification = fpa["classification"]
        if type(classification) is not str:
            raise S9PublicationGateError("S9_APPROVAL_MALFORMED")
        if classification == "APPROVAL_REVOKED":
            raise S9PublicationGateError("S9_APPROVAL_REVOKED")
        if classification == "APPROVAL_EXPIRED":
            raise S9PublicationGateError("S9_APPROVAL_EXPIRED")
        if classification in {
            "UNAUTHORIZED_STORAGE_DRIFT",
            "STORAGE_CORRUPTION",
            "TRANSIENT_FAILURE",
        }:
            raise S9PublicationGateError("S9_APPROVAL_DRIFT_OR_UNAPPROVED", reason=classification)
        if classification not in S9_ALLOWED_APPROVAL_CLASSIFICATIONS:
            raise S9PublicationGateError("S9_APPROVAL_MALFORMED")

        approved = fpa["approved"]
        if type(approved) is not bool:
            raise S9PublicationGateError("S9_APPROVAL_MALFORMED")
        if approved is not True:
            raise S9PublicationGateError("S9_APPROVAL_NOT_APPROVED")
        if fpa["error_code"] is not None or fpa["error_detail"] is not None:
            raise S9PublicationGateError("S9_APPROVAL_INCONSISTENT")

        selection_sha = _require_sha256(fpa["selection_canonical_sha256"], "S9_APPROVAL_MALFORMED")
        approval_id = fpa["approval_id"]
        approval_raw_sha = fpa["approval_raw_sha256"]
        if (approval_id is None) != (approval_raw_sha is None):
            raise S9PublicationGateError("S9_APPROVAL_BINDING_INCONSISTENT")
        if approval_id is None:
            if self._require_explicit_approval:
                raise S9PublicationGateError("S9_APPROVAL_BINDING_MISSING")
        else:
            if type(approval_id) is not str or IDENTIFIER_RE.fullmatch(approval_id) is None:
                raise S9PublicationGateError("S9_APPROVAL_MALFORMED")
            _require_sha256(approval_raw_sha, "S9_APPROVAL_MALFORMED")

        checked_at = _parse_utc_iso8601(fpa["checked_at_utc"])
        if checked_at != effective_now:
            raise S9PublicationGateError("S9_STALE_APPROVAL_CHECK_TIMESTAMP")
        _validate_deferred_next_generation(
            fpa["deferred_next_generation"], classification=classification
        )
        return (
            selection_sha,
            approval_id,
            approval_raw_sha,
            classification,
            _format_utc_iso8601(checked_at),
        )

    def prepare_publication_intent(
        self,
        cycle_id: str,
        *,
        card_id: str | None = None,
        known_shadow_card_ids: Collection[str] | None = None,
        card: Mapping[str, Any] | None = None,
        now_utc: datetime | None = None,
    ) -> S9PublicationIntent:
        """Verify publishability via trusted dependency and return dry-run intent only."""
        _require_sha256(cycle_id, "S9_INVALID_CYCLE_ID")
        if card_id is not None:
            _require_sha256(card_id, "S9_INVALID_CARD_ID")
        shadow_set = _normalize_shadow_ids(known_shadow_card_ids)
        effective_now = self._resolve_now_utc(now_utc)

        raw = self._invoke_verifier(cycle_id, effective_now)
        if not isinstance(raw, Mapping) or set(raw.keys()) != S9_VERIFY_ENVELOPE_KEYS:
            raise S9PublicationGateError("S9_ENVELOPE_MALFORMED")

        raw_cycle_id = _require_sha256(raw["cycle_id"], "S9_ENVELOPE_MALFORMED")
        if not hmac.compare_digest(raw_cycle_id, cycle_id):
            raise S9PublicationGateError("S9_CYCLE_IDENTITY_MISMATCH")

        cycle_status = raw["status"]
        if type(cycle_status) is not str:
            raise S9PublicationGateError("S9_ENVELOPE_MALFORMED")
        if cycle_status in S9_NON_PUBLISHABLE_CYCLE_STATUSES:
            raise S9PublicationGateError("S9_CYCLE_NOT_TERMINAL_PUBLISHABLE", reason=cycle_status)
        if cycle_status not in S9_PUBLISHABLE_CYCLE_STATUSES:
            raise S9PublicationGateError("S9_STATUS_INVALID")

        cycle_receipt_id = _require_sha256(raw["cycle_receipt_id"], "S9_ENVELOPE_MALFORMED")
        logical_pub_id = _require_sha256(raw["logical_publication_id"], "S9_ENVELOPE_MALFORMED")
        recovery_identity_id = _require_sha256(
            raw["recovery_identity_id"], "S9_ENVELOPE_MALFORMED"
        )

        raw_cards = raw["production_card_ids"]
        if not isinstance(raw_cards, (list, tuple)):
            raise S9PublicationGateError("S9_ENVELOPE_MALFORMED")
        if not raw_cards:
            raise S9PublicationGateError("S9_NO_PRODUCTION_CARDS")

        validated_cards: list[str] = []
        seen_cards: set[str] = set()
        for entry in raw_cards:
            if type(entry) is not str:
                raise S9PublicationGateError("S9_ENVELOPE_MALFORMED")
            if "shadow" in entry.lower():
                raise S9PublicationGateError("S9_SHADOW_CARD_FORBIDDEN")
            cid = _require_sha256(entry, "S9_ENVELOPE_MALFORMED")
            if cid in seen_cards:
                raise S9PublicationGateError("S9_DUPLICATE_PRODUCTION_CARD_ID")
            if cid in shadow_set:
                raise S9PublicationGateError("S9_SHADOW_CARD_FORBIDDEN")
            seen_cards.add(cid)
            validated_cards.append(cid)
        prod_ids = tuple(validated_cards)

        expected_lpub = compute_expected_logical_publication_id(cycle_id, prod_ids)
        if not hmac.compare_digest(logical_pub_id, expected_lpub):
            raise S9PublicationGateError("S9_LOGICAL_PUBLICATION_BINDING_MISMATCH")

        if raw["dedup_scope"] != S9_DEDUP_SCOPE_IN_PROCESS:
            raise S9PublicationGateError("S9_FLAGS_INCONSISTENT")
        ext_wired = raw["external_delivery_wired"]
        if type(ext_wired) is not bool or ext_wired is not False:
            raise S9PublicationGateError("S9_EXTERNAL_DELIVERY_FLAG_INVALID")
        cross_db = raw["cross_database_atomicity_claimed"]
        if type(cross_db) is not bool or cross_db is not False:
            raise S9PublicationGateError("S9_CROSS_DB_ATOMICITY_CLAIM_FORBIDDEN")

        selection_sha, approval_id, approval_raw_sha, classification, checked_at_utc = (
            self._validate_approval_block(
                raw["final_publication_approval"],
                cycle_id=cycle_id,
                effective_now=effective_now,
            )
        )

        if card_id is not None:
            if card_id in shadow_set:
                raise S9PublicationGateError("S9_SHADOW_CARD_FORBIDDEN")
            if card_id not in seen_cards:
                raise S9PublicationGateError("S9_CARD_NOT_IN_PRODUCTION_IDS")
        if card is not None:
            _validate_card_payload(
                card,
                expected_card_id=card_id,
                production_card_ids=prod_ids,
                shadow_set=shadow_set,
            )

        intent_digest = _compute_intent_digest(
            cycle_id=cycle_id,
            cycle_status=cycle_status,
            cycle_receipt_id=cycle_receipt_id,
            logical_publication_id=logical_pub_id,
            recovery_identity_id=recovery_identity_id,
            production_card_ids=prod_ids,
            target_card_id=card_id,
            selection_canonical_sha256=selection_sha,
            approval_id=approval_id,
            approval_raw_sha256=approval_raw_sha,
        )
        return S9PublicationIntent(
            schema=S9_PUBLICATION_INTENT_SCHEMA,
            mode=S9_PUBLICATION_INTENT_MODE,
            cycle_id=cycle_id,
            cycle_status=cycle_status,
            cycle_receipt_id=cycle_receipt_id,
            logical_publication_id=logical_pub_id,
            recovery_identity_id=recovery_identity_id,
            production_card_ids=prod_ids,
            target_card_id=card_id,
            selection_canonical_sha256=selection_sha,
            approval_id=approval_id,
            approval_raw_sha256=approval_raw_sha,
            approval_classification=classification,
            checked_at_utc=checked_at_utc,
            intent_digest=intent_digest,
        )

    @staticmethod
    def _validate_intent_integrity(intent: object) -> datetime:
        if not isinstance(intent, S9PublicationIntent):
            raise S9PublicationGateError("S9_INVALID_INTENT")
        if (
            intent.schema != S9_PUBLICATION_INTENT_SCHEMA
            or intent.mode != S9_PUBLICATION_INTENT_MODE
            or intent.dedup_scope != S9_DEDUP_SCOPE_IN_PROCESS
            or intent.send_authority_granted is not False
            or intent.durable_claim_acquired is not False
            or intent.external_delivery_wired is not False
            or intent.cross_database_atomicity_claimed is not False
            or intent.cached_intent_is_approval is not False
            or intent.verifier_authenticity_claimed is not False
            or intent.cycle_status not in S9_PUBLISHABLE_CYCLE_STATUSES
            or intent.approval_classification not in S9_ALLOWED_APPROVAL_CLASSIFICATIONS
        ):
            raise S9PublicationGateError("S9_INTENT_TAMPERED")
        if not (
            _is_sha256(intent.cycle_id)
            and _is_sha256(intent.cycle_receipt_id)
            and _is_sha256(intent.logical_publication_id)
            and _is_sha256(intent.recovery_identity_id)
            and _is_sha256(intent.selection_canonical_sha256)
            and _is_sha256(intent.intent_digest)
        ):
            raise S9PublicationGateError("S9_INTENT_TAMPERED")
        if (intent.approval_id is None) != (intent.approval_raw_sha256 is None):
            raise S9PublicationGateError("S9_INTENT_TAMPERED")
        if intent.approval_id is not None and (
            type(intent.approval_id) is not str
            or IDENTIFIER_RE.fullmatch(intent.approval_id) is None
            or not _is_sha256(intent.approval_raw_sha256)
        ):
            raise S9PublicationGateError("S9_INTENT_TAMPERED")
        if type(intent.production_card_ids) is not tuple or not intent.production_card_ids:
            raise S9PublicationGateError("S9_INTENT_TAMPERED")
        try:
            expected_lpub = compute_expected_logical_publication_id(
                intent.cycle_id, intent.production_card_ids
            )
        except S9PublicationGateError:
            raise S9PublicationGateError("S9_INTENT_TAMPERED") from None
        if not hmac.compare_digest(intent.logical_publication_id, expected_lpub):
            raise S9PublicationGateError("S9_INTENT_TAMPERED")
        if intent.target_card_id is not None and (
            not _is_sha256(intent.target_card_id)
            or intent.target_card_id not in intent.production_card_ids
        ):
            raise S9PublicationGateError("S9_INTENT_TAMPERED")
        expected_digest = _compute_intent_digest(
            cycle_id=intent.cycle_id,
            cycle_status=intent.cycle_status,
            cycle_receipt_id=intent.cycle_receipt_id,
            logical_publication_id=intent.logical_publication_id,
            recovery_identity_id=intent.recovery_identity_id,
            production_card_ids=intent.production_card_ids,
            target_card_id=intent.target_card_id,
            selection_canonical_sha256=intent.selection_canonical_sha256,
            approval_id=intent.approval_id,
            approval_raw_sha256=intent.approval_raw_sha256,
        )
        if not hmac.compare_digest(intent.intent_digest, expected_digest):
            raise S9PublicationGateError("S9_INTENT_TAMPERED")
        try:
            return _parse_utc_iso8601(intent.checked_at_utc)
        except S9PublicationGateError:
            raise S9PublicationGateError("S9_INTENT_TAMPERED") from None

    def recheck_publication_intent(
        self,
        intent: S9PublicationIntent,
        *,
        expected_card_id: str | None = None,
        known_shadow_card_ids: Collection[str] | None = None,
        card: Mapping[str, Any] | None = None,
        now_utc: datetime | None = None,
        max_intent_age_seconds: int = DEFAULT_MAX_INTENT_AGE_SECONDS,
    ) -> S9PublicationIntent:
        """Perform a fresh non-cached recheck immediately before visibility/claim/send."""
        if (
            type(max_intent_age_seconds) is not int
            or not 0 <= max_intent_age_seconds <= MAX_INTENT_AGE_SECONDS
        ):
            raise S9PublicationGateError("S9_INVALID_ARGUMENT")
        intent_checked_at = self._validate_intent_integrity(intent)

        if expected_card_id is not None:
            _require_sha256(expected_card_id, "S9_INVALID_CARD_ID")
            if intent.target_card_id is not None and not hmac.compare_digest(
                expected_card_id, intent.target_card_id
            ):
                raise S9PublicationGateError("S9_CARD_BINDING_MISMATCH")
            if expected_card_id not in intent.production_card_ids:
                raise S9PublicationGateError("S9_CARD_NOT_IN_PRODUCTION_IDS")

        effective_now = self._resolve_now_utc(now_utc)
        if effective_now < intent_checked_at:
            raise S9PublicationGateError("S9_CLOCK_REGRESSION")
        if (effective_now - intent_checked_at).total_seconds() > max_intent_age_seconds:
            raise S9PublicationGateError("S9_STALE_INTENT")

        target_card = expected_card_id if expected_card_id is not None else intent.target_card_id
        fresh = self.prepare_publication_intent(
            intent.cycle_id,
            card_id=target_card,
            known_shadow_card_ids=known_shadow_card_ids,
            card=card,
            now_utc=effective_now,
        )

        pinned_unchanged = (
            hmac.compare_digest(fresh.cycle_id, intent.cycle_id)
            and fresh.cycle_status == intent.cycle_status
            and hmac.compare_digest(fresh.cycle_receipt_id, intent.cycle_receipt_id)
            and hmac.compare_digest(fresh.logical_publication_id, intent.logical_publication_id)
            and hmac.compare_digest(fresh.recovery_identity_id, intent.recovery_identity_id)
            and fresh.production_card_ids == intent.production_card_ids
            and hmac.compare_digest(
                fresh.selection_canonical_sha256, intent.selection_canonical_sha256
            )
            and fresh.approval_id == intent.approval_id
            and fresh.approval_raw_sha256 == intent.approval_raw_sha256
        )
        if not pinned_unchanged:
            raise S9PublicationGateError("S9_PINNED_IDENTITY_CHANGED")
        return fresh

    def make_recheck_callback(
        self,
        intent: S9PublicationIntent,
        *,
        expected_card_id: str | None = None,
        known_shadow_card_ids: Collection[str] | None = None,
        card: Mapping[str, Any] | None = None,
        clock_utc: Callable[[], datetime] | None = None,
        max_intent_age_seconds: int = DEFAULT_MAX_INTENT_AGE_SECONDS,
    ) -> Callable[[], S9PublicationIntent]:
        """Build a zero-arg revalidate callable suitable for future FeishuSender wiring."""
        if (
            type(max_intent_age_seconds) is not int
            or not 0 <= max_intent_age_seconds <= MAX_INTENT_AGE_SECONDS
        ):
            raise S9PublicationGateError("S9_INVALID_ARGUMENT")
        self._validate_intent_integrity(intent)
        if expected_card_id is not None:
            _require_sha256(expected_card_id, "S9_INVALID_CARD_ID")
        if clock_utc is not None and (
            not callable(clock_utc) or isinstance(clock_utc, (type, Mapping))
        ):
            raise S9PublicationGateError("S9_CLOCK_INVALID")

        def _revalidate() -> S9PublicationIntent:
            now = _sample_clock_utc(clock_utc) if clock_utc is not None else None
            return self.recheck_publication_intent(
                intent,
                expected_card_id=expected_card_id,
                known_shadow_card_ids=known_shadow_card_ids,
                card=card,
                now_utc=now,
                max_intent_age_seconds=max_intent_age_seconds,
            )

        return _revalidate


def build_dual_delivery_identity(
    intent: S9PublicationIntent,
    *,
    card_id: str,
    receive_id: str,
    card_digest: str,
) -> S9DualDeliveryIdentity:
    """Pair S9 logical cycle publication IDs with unchanged DeliveryKey."""
    S9PublicationGate._validate_intent_integrity(intent)
    _require_sha256(card_id, "S9_INVALID_CARD_ID")
    if intent.target_card_id is not None and not hmac.compare_digest(
        card_id, intent.target_card_id
    ):
        raise S9PublicationGateError("S9_CARD_BINDING_MISMATCH")
    if card_id not in intent.production_card_ids:
        raise S9PublicationGateError("S9_CARD_NOT_IN_PRODUCTION_IDS")
    if type(receive_id) is not str or RECEIVE_ID_RE.fullmatch(receive_id) is None:
        raise S9PublicationGateError("S9_INVALID_DESTINATION")
    _require_sha256(card_digest, "S9_INVALID_CARD_DIGEST")

    delivery_key = DeliveryKey(card_id, receive_id, card_digest)
    return S9DualDeliveryIdentity(
        schema=S9_DUAL_DELIVERY_IDENTITY_SCHEMA,
        cycle_id=intent.cycle_id,
        cycle_receipt_id=intent.cycle_receipt_id,
        logical_publication_id=intent.logical_publication_id,
        recovery_identity_id=intent.recovery_identity_id,
        card_id=card_id,
        receive_id=receive_id,
        card_digest=card_digest,
        delivery_key=delivery_key,
        provider_uuid=delivery_key.provider_uuid(),
    )


def _normalize_canonical_local_path(value: Path | str, *, label: str) -> Path:
    if isinstance(value, Path):
        raw = value.as_posix()
    elif type(value) is str:
        raw = value
    else:
        raise S9PublicationGateError("S9_UNTRUSTED_PATH", reason=label)
    if not raw or not raw.startswith("/") or "\x00" in raw:
        raise S9PublicationGateError("S9_UNTRUSTED_PATH", reason=label)
    path = Path(raw)
    if path.as_posix() != raw or path.anchor != "/" or ".." in path.parts:
        raise S9PublicationGateError("S9_UNTRUSTED_PATH", reason=label)
    return path


def _validate_trusted_local_path(
    value: Path | str,
    *,
    label: str,
    is_dir: bool,
    expected_uid: int | None = None,
    require_owner_only_mode: bool = True,
    forbid_protected_components: bool = False,
) -> Path:
    """Walk path with O_NOFOLLOW from '/', rejecting symlinks, bad ownership, or lax modes."""
    from quant_core.strategy_journal_v2 import FORBIDDEN_PATH_COMPONENTS

    path = _normalize_canonical_local_path(value, label=label)
    if forbid_protected_components and FORBIDDEN_PATH_COMPONENTS.intersection(path.parts):
        raise S9PublicationGateError("S9_UNTRUSTED_PATH", reason=label)

    uid = os.geteuid() if expected_uid is None else expected_uid
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    if is_dir:
        fd = os.open("/", dir_flags)
        try:
            for part in path.parts[1:]:
                next_fd = os.open(part, dir_flags, dir_fd=fd)
                os.close(fd)
                fd = next_fd
            info = os.fstat(fd)
        except OSError as exc:
            raise S9PublicationGateError("S9_UNTRUSTED_PATH", reason=f"{label}:{exc.errno}") from None
        finally:
            with suppress(OSError):
                os.close(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid:
            raise S9PublicationGateError("S9_UNTRUSTED_PATH", reason=label)
        mode = stat.S_IMODE(info.st_mode)
        if require_owner_only_mode and (mode & 0o077) != 0:
            raise S9PublicationGateError("S9_UNTRUSTED_PATH", reason=label)
        if (mode & 0o022) != 0:
            raise S9PublicationGateError("S9_UNTRUSTED_PATH", reason=label)
        return path

    parent = path.parent
    parent_fd = os.open("/", dir_flags)
    try:
        for part in parent.parts[1:]:
            next_fd = os.open(part, dir_flags, dir_fd=parent_fd)
            os.close(parent_fd)
            parent_fd = next_fd
        parent_st = os.fstat(parent_fd)
        if parent_st.st_uid != uid or (stat.S_IMODE(parent_st.st_mode) & 0o022) != 0:
            raise S9PublicationGateError("S9_UNTRUSTED_PATH", reason=label)
        file_fd = os.open(
            path.name,
            os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent_fd,
        )
        try:
            info = os.fstat(file_fd)
        finally:
            os.close(file_fd)
    except S9PublicationGateError:
        raise
    except OSError as exc:
        raise S9PublicationGateError("S9_UNTRUSTED_PATH", reason=f"{label}:{exc.errno}") from None
    finally:
        with suppress(OSError):
            os.close(parent_fd)

    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != uid:
        raise S9PublicationGateError("S9_UNTRUSTED_PATH", reason=label)
    mode = stat.S_IMODE(info.st_mode)
    if (mode & 0o022) != 0 or (mode & 0o111) != 0:
        raise S9PublicationGateError("S9_UNTRUSTED_PATH", reason=label)
    if require_owner_only_mode and mode != 0o600:
        raise S9PublicationGateError("S9_UNTRUSTED_PATH", reason=label)
    return path


def _verify_delivery_target_from_paths(
    *,
    approval_path: Path,
    feishu_config_path: Path | None,
    expected_uid: int | None,
    require_owner_only_mode: bool,
    receive_id: str,
    feishu_config_sha256: str | None,
    intent: S9PublicationIntent | None,
    now_utc: datetime,
) -> dict[str, str]:
    from quant_core.strategy_selection import (
        MAX_BOUND_FILE_BYTES,
        SelectionError,
        load_approval_file,
        read_safe_regular_bytes,
    )

    try:
        approval = load_approval_file(
            approval_path,
            now_utc=now_utc,
            expected_uid=expected_uid,
            require_owner_only_mode=require_owner_only_mode,
        )
    except SelectionError as exc:
        raise S9PublicationGate._map_verifier_exception(exc) from None

    if not hmac.compare_digest(receive_id, approval.approved_destination):
        raise S9PublicationGateError("S9_DESTINATION_NOT_APPROVED")

    if (
        intent is not None
        and intent.approval_classification == "UNCHANGED"
        and intent.approval_raw_sha256 is not None
        and not hmac.compare_digest(approval.raw_sha256, intent.approval_raw_sha256)
    ):
        raise S9PublicationGateError("S9_PINNED_IDENTITY_CHANGED")

    if feishu_config_sha256 is not None and not hmac.compare_digest(
        feishu_config_sha256, approval.feishu_config_sha256
    ):
        raise S9PublicationGateError("S9_FEISHU_CONFIG_MISMATCH")

    if feishu_config_path is not None:
        try:
            raw = read_safe_regular_bytes(
                feishu_config_path,
                label="feishu_config_sha256",
                max_bytes=MAX_BOUND_FILE_BYTES,
                expected_uid=expected_uid,
                require_owner_only_mode=require_owner_only_mode,
            )
        except SelectionError as exc:
            raise S9PublicationGate._map_verifier_exception(exc) from None
        actual_sha = hashlib.sha256(raw).hexdigest()
        if not hmac.compare_digest(actual_sha, approval.feishu_config_sha256):
            raise S9PublicationGateError("S9_FEISHU_CONFIG_MISMATCH")
        if feishu_config_sha256 is not None and not hmac.compare_digest(feishu_config_sha256, actual_sha):
            raise S9PublicationGateError("S9_FEISHU_CONFIG_MISMATCH")

    return {
        "approved_destination": approval.approved_destination,
        "feishu_config_sha256": approval.feishu_config_sha256,
        "approval_id": approval.approval_id,
        "approval_raw_sha256": approval.raw_sha256,
    }


@dataclass(frozen=True, slots=True)
class S9ReadOnlyVerifierConfig:
    """Owner-protected local binding paths for read-only bridge-side S9 verification."""

    shadow_root: Path
    selection_path: Path
    approval_path: Path
    config_path: Path
    release_manifest_path: Path
    feishu_config_path: Path
    expected_uid: int | None = None
    require_owner_only_mode: bool = True

    def validate(self) -> S9ReadOnlyVerifierConfig:
        if type(self.require_owner_only_mode) is not bool:
            raise S9PublicationGateError("S9_INVALID_ARGUMENT")
        if self.expected_uid is not None and (type(self.expected_uid) is not int or self.expected_uid < 0):
            raise S9PublicationGateError("S9_INVALID_ARGUMENT")
        sh = _validate_trusted_local_path(
            self.shadow_root,
            label="shadow_root",
            is_dir=True,
            expected_uid=self.expected_uid,
            require_owner_only_mode=self.require_owner_only_mode,
            forbid_protected_components=True,
        )
        sel = _validate_trusted_local_path(
            self.selection_path,
            label="selection_path",
            is_dir=False,
            expected_uid=self.expected_uid,
            require_owner_only_mode=self.require_owner_only_mode,
        )
        appr = _validate_trusted_local_path(
            self.approval_path,
            label="approval_path",
            is_dir=False,
            expected_uid=self.expected_uid,
            require_owner_only_mode=self.require_owner_only_mode,
        )
        cfg = _validate_trusted_local_path(
            self.config_path,
            label="config_path",
            is_dir=False,
            expected_uid=self.expected_uid,
            require_owner_only_mode=self.require_owner_only_mode,
        )
        rel = _validate_trusted_local_path(
            self.release_manifest_path,
            label="release_manifest_path",
            is_dir=False,
            expected_uid=self.expected_uid,
            require_owner_only_mode=False,
        )
        fei = _validate_trusted_local_path(
            self.feishu_config_path,
            label="feishu_config_path",
            is_dir=False,
            expected_uid=self.expected_uid,
            require_owner_only_mode=self.require_owner_only_mode,
        )
        return S9ReadOnlyVerifierConfig(
            shadow_root=sh,
            selection_path=sel,
            approval_path=appr,
            config_path=cfg,
            release_manifest_path=rel,
            feishu_config_path=fei,
            expected_uid=self.expected_uid,
            require_owner_only_mode=self.require_owner_only_mode,
        )


class TrustedS9ReadOnlyVerifier:
    """Strictly read-only S9 verifier reconstructed locally from protected owner paths.

    Performs ZERO DB creation, ZERO file writes, and ZERO credential leaks. Re-validates
    every path against symlink/permission tampering on every verification call.
    """

    readonly_verifier = True

    def __init__(self, config: S9ReadOnlyVerifierConfig) -> None:
        if not isinstance(config, S9ReadOnlyVerifierConfig):
            raise S9PublicationGateError("S9_VERIFIER_INVALID")
        validated = config.validate()
        from quant_core.strategy_catalog import DEFAULT_STRATEGY_CATALOG
        from quant_core.strategy_runtime import StrategyRuntime
        from quant_core.strategy_selection import SelectionManager

        self._config = validated
        self._selection_manager = SelectionManager(
            catalog=DEFAULT_STRATEGY_CATALOG,
            selection_path=validated.selection_path,
            approval_path=validated.approval_path,
            config_path=validated.config_path,
            release_manifest_path=validated.release_manifest_path,
            feishu_config_path=validated.feishu_config_path,
            expected_uid=validated.expected_uid,
            require_owner_only_mode=validated.require_owner_only_mode,
            allow_unapproved_synthetic=False,
        )
        self._runtime = StrategyRuntime.for_readonly_verification(
            shadow_root=validated.shadow_root,
            selection_manager=self._selection_manager,
            catalog=DEFAULT_STRATEGY_CATALOG,
        )

    @property
    def config(self) -> S9ReadOnlyVerifierConfig:
        return self._config

    @property
    def runtime(self) -> Any:
        return self._runtime

    def verify_cycle_publishable(
        self, cycle_id: str, *, now_utc: datetime | None = None
    ) -> Mapping[str, Any]:
        self._config.validate()
        return self._runtime.verify_cycle_publishable(cycle_id, now_utc=now_utc)

    def resolve_latest_publishable_cycle_id(self) -> str:
        self._config.validate()
        return self._runtime.resolve_latest_publishable_cycle_id()

    def verify_delivery_target(
        self,
        *,
        receive_id: str,
        feishu_config_sha256: str | None = None,
        intent: S9PublicationIntent | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, str]:
        self._config.validate()
        effective_now = (
            _require_utc_datetime(now_utc, error_code="S9_INVALID_ARGUMENT")
            if now_utc is not None
            else datetime.now(UTC)
        )
        return _verify_delivery_target_from_paths(
            approval_path=self._config.approval_path,
            feishu_config_path=self._config.feishu_config_path,
            expected_uid=self._config.expected_uid,
            require_owner_only_mode=self._config.require_owner_only_mode,
            receive_id=receive_id,
            feishu_config_sha256=feishu_config_sha256,
            intent=intent,
            now_utc=effective_now,
        )


def build_readonly_s9_gate(
    config: S9ReadOnlyVerifierConfig,
    *,
    clock_utc: Callable[[], datetime] | None = None,
) -> S9PublicationGate:
    """Reconstruct a fail-closed, strictly read-only S9PublicationGate from local owner paths."""
    verifier = TrustedS9ReadOnlyVerifier(config)
    return S9PublicationGate(
        verifier,
        clock_utc=clock_utc,
        require_explicit_approval=True,
    )
