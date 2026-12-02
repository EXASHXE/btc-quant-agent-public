"""Read-only S9 cycle lineage projected from independently verified receipts."""

from dataclasses import dataclass
from pathlib import Path
import re

from .strategy_journal_v2 import TERMINAL_COMPLETED_CYCLE_STATUSES, CycleReceiptReaderV2


@dataclass(frozen=True, slots=True)
class CycleLineageStatusV1:
    cycle_id: str
    latest_receipt: dict | None

    @classmethod
    def read(cls, receipt_path, *, cycle_id):
        if type(cycle_id) is not str or re.fullmatch(r"[0-9a-f]{64}", cycle_id) is None:
            raise ValueError("CYCLE_LINEAGE_ID")
        path = Path(receipt_path)
        receipt = (CycleReceiptReaderV2(path).latest_for_cycle(cycle_id)
                   if path.exists() or path.is_symlink() else None)
        return cls(cycle_id, cls._project_receipt(receipt) if receipt is not None else None)

    @staticmethod
    def _project_receipt(receipt):
        boundary = receipt["boundary_identity"]
        return {
            "receipt_id": receipt["receipt_id"],
            "receipt_sha256": receipt["sha256"],
            "cycle_status": receipt["status"],
            "cycle_ms": boundary["cycle_ms"],
            "bar_cutoff_ms": boundary["bar_cutoff_ms"],
            "boundary_sha256": boundary["boundary_digest"],
            "generation_id": boundary["generation_id"],
            "source_publication_sha256": boundary["source_publication_sha256"],
            "source_origin": boundary["source_origin"],
            "evidence_lane": boundary["evidence_lane"],
            "selection_id": boundary["selection_id"],
            "selection_generation": boundary["selection_generation"],
            "selection_sha256": boundary["selection_canonical_sha256"],
            "default_b2_fallback": boundary["is_default_fallback"],
            "approval_id": boundary["approval_id"],
            "eligible_strategy": boundary["eligible_identity"]["strategy_id"],
            "eligible_strategy_version": boundary["eligible_identity"]["strategy_version"],
            "eligible_spec_sha256": boundary["eligible_identity"]["spec_sha256"],
            "shadow_strategies": tuple(slot["strategy_id"] for slot in boundary["shadow_identities"]),
            "completed_steps": len(receipt["completed_steps"]),
            "pending_steps": len(receipt["pending_steps"]),
            "halt_classification": receipt["halt_classification"],
            "halt_error_code": receipt["halt_error_code"],
            "recovery_identity_id": receipt["recovery_identity_id"],
            "deferred_next_generation": (receipt["deferred_next_generation"] or {}).get("generation"),
            "committed_card_ids": tuple(receipt["committed_card_ids"]),
            "production_card_ids": tuple(receipt["production_card_ids_deduped"]),
            "publication_suppressed": receipt["publication_suppressed"],
            "logical_publication_id": receipt["logical_publication_id"],
        }

    def to_json_object(self):
        receipt = self.latest_receipt
        return {
            "schema": "CYCLE_LINEAGE_STATUS_V1",
            "cycle_id": self.cycle_id,
            "receipt_availability": "AVAILABLE" if receipt is not None else "CYCLE_RECEIPT_UNAVAILABLE",
            "completed_cycle": (receipt["cycle_status"] in TERMINAL_COMPLETED_CYCLE_STATUSES
                                if receipt is not None else None),
            "s9_default": "DEFAULT_OFF",
            "promotion_authority": "NONE",
            "latest_receipt": dict(receipt) if receipt is not None else None,
        }
