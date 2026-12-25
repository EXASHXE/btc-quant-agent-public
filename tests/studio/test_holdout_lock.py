"""Sealed Research Registry v0.3.12 and ordinary-research Final Holdout lock."""

from __future__ import annotations

import json
import sqlite3
from hashlib import sha256
from pathlib import Path

import pytest
from quant_research.registry import (
    SEALED_FINAL_HOLDOUT_APP_ID,
    ExperimentRegistry,
    ResearchError,
)
from quant_research.step4.dev_loader import DEV_CUTOFF_MS, ConsumedDevScope, HoldoutBoundaryError
from quant_research.studio.data.exogenous import ACTIVE_DEV_END_MS, HARD_WALL_MS

REGISTRY_SHA256 = "018c46a34cc960dc53d53e96768d11ede39e5d973fd25175cbdaee240d170334"
HOLDOUT_START_MS = 1_777_593_600_000  # 2026-05-01T00:00:00Z


def test_registry_policy_and_ordinary_research_holdout_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = Path(__file__).with_name("fixtures") / "research_registry_v0.3.12.json"
    raw = registry.read_bytes()
    assert sha256(raw).hexdigest() == REGISTRY_SHA256
    policy = json.loads(raw)
    assert policy["registry_version"] == "v0.3.12"
    assert policy["runtime_maximum_stage"] == "OPPORTUNITY_ONLY"
    assert policy["final_holdout"] == "SEALED"

    # Active DEV / S2 hard boundary must strictly lock out >= 2026-05-01T00:00:00Z
    assert DEV_CUTOFF_MS == HOLDOUT_START_MS
    assert HARD_WALL_MS == HOLDOUT_START_MS
    assert ACTIVE_DEV_END_MS <= HOLDOUT_START_MS
    with pytest.raises(HoldoutBoundaryError):
        ConsumedDevScope(
            start_ms=HOLDOUT_START_MS - 3_600_000,
            end_ms=HOLDOUT_START_MS + 1,
            tiers=("internal_audit",),
        )

    # A renamed synthetic SQLite store bearing the sealed Holdout application ID must be
    # rejected BEFORE sqlite3.connect() is invoked, leaving the file bytes untouched.
    header = b"SQLite format 3\0" + bytes(52) + SEALED_FINAL_HOLDOUT_APP_ID.to_bytes(4, "big")
    sample = tmp_path / "renamed-sealed-fixture.sqlite"
    sample.write_bytes(header)
    connect_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    real_connect = sqlite3.connect

    def _counting_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        connect_calls.append((args, kwargs))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", _counting_connect)
    with pytest.raises(ResearchError, match="SEALED_FINAL_HOLDOUT"):
        ExperimentRegistry(sample).list()
    assert connect_calls == []
    assert sample.read_bytes() == header
