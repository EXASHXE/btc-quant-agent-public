"""Sealed Research Registry v0.3.12 and ordinary-research Final Holdout lock."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path

import pytest
from quant_research import registry as reg_mod
from quant_research.registry import (
    SEALED_FINAL_HOLDOUT_APP_ID,
    ExperimentRegistry,
    ResearchError,
)
from quant_research.step4.dev_loader import DEV_CUTOFF_MS, ConsumedDevScope, HoldoutBoundaryError
from quant_research.studio.data.exogenous import ACTIVE_DEV_END_MS, HARD_WALL_MS

REGISTRY_SHA256 = "018c46a34cc960dc53d53e96768d11ede39e5d973fd25175cbdaee240d170334"
HOLDOUT_START_MS = 1_777_593_600_000  # 2026-05-01T00:00:00Z


def _competing_begin_immediate(db_path: Path) -> str:
    return subprocess.check_output(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            (
                "import sqlite3, sys\n"
                "db = sqlite3.connect(sys.argv[1], timeout=0)\n"
                "try:\n"
                "    db.execute('BEGIN IMMEDIATE')\n"
                "except sqlite3.OperationalError as exc:\n"
                "    print(exc)\n"
                "else:\n"
                "    print('acquired')\n"
                "    db.rollback()\n"
                "db.close()\n"
            ),
            str(db_path),
        ],
        text=True,
    ).strip()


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

    # Both a 72-byte header-only file and a valid synthetic SQLite DB bearing the sealed
    # Holdout application ID must be rejected BEFORE sqlite3.connect(), bytes unchanged.
    header = b"SQLite format 3\0" + bytes(52) + SEALED_FINAL_HOLDOUT_APP_ID.to_bytes(4, "big")
    sample = tmp_path / "renamed-sealed-fixture.sqlite"
    sample.write_bytes(header)

    valid_canary = tmp_path / "valid-sealed-canary.sqlite"
    with sqlite3.connect(valid_canary) as db:
        db.execute(f"PRAGMA application_id={SEALED_FINAL_HOLDOUT_APP_ID}")
        db.execute("CREATE TABLE canary(x)")
    db.close()

    connect_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    real_connect = sqlite3.connect

    def _counting_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        connect_calls.append((args, kwargs))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", _counting_connect)
    for target in (sample, valid_canary):
        before = target.read_bytes()
        with pytest.raises(ResearchError, match="SEALED_FINAL_HOLDOUT"):
            ExperimentRegistry(target).list()
        assert connect_calls == []
        assert target.read_bytes() == before


def test_registry_concurrent_read_preserves_posix_lock_and_integrity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """N1: Same-process reader must not open/close an extra FD and drop register()'s POSIX lock."""
    db_path = tmp_path / "registry-concurrency.sqlite"
    reg = ExperimentRegistry(db_path)
    manifest_h = "a" * 64
    reg.register(
        dataset_manifest_hash=manifest_h,
        spec_hash="b" * 64,
        split_config={},
        metrics_summary={},
    )

    observed: dict[str, object] = {}
    orig_digest = reg_mod._digest
    research_src = str(Path(reg_mod.__file__).resolve().parents[1])

    def _paused_digest(value: object) -> str:
        observed["writer_before"] = _competing_begin_immediate(db_path)
        with ThreadPoolExecutor(1) as pool:
            observed["reader_count"] = len(pool.submit(reg.list).result())
        observed["writer_after"] = _competing_begin_immediate(db_path)
        observed["child_register"] = subprocess.check_output(
            [
                sys.executable,
                "-B",
                "-c",
                (
                    "import sqlite3, sys\n"
                    "sys.path.insert(0, sys.argv[1])\n"
                    "from quant_research.registry import ExperimentRegistry\n"
                    "real = sqlite3.connect\n"
                    "def quick(*a, **kw):\n"
                    "    kw['timeout'] = 0.1\n"
                    "    return real(*a, **kw)\n"
                    "sqlite3.connect = quick\n"
                    "try:\n"
                    "    row = ExperimentRegistry(sys.argv[2]).register(\n"
                    "        dataset_manifest_hash='a' * 64,\n"
                    "        spec_hash='c' * 64,\n"
                    "        split_config={},\n"
                    "        metrics_summary={},\n"
                    "    )\n"
                    "    print(row.trial_index)\n"
                    "except sqlite3.Error as exc:\n"
                    "    print(exc)\n"
                ),
                research_src,
                str(db_path),
            ],
            text=True,
        ).strip()
        return orig_digest(value)

    monkeypatch.setattr(reg_mod, "_digest", _paused_digest)
    rec = reg.register(
        dataset_manifest_hash=manifest_h,
        spec_hash="d" * 64,
        split_config={},
        metrics_summary={},
    )

    assert rec.trial_index == 2
    assert observed["reader_count"] == 1
    assert "locked" in str(observed["writer_before"]).lower()
    assert "locked" in str(observed["writer_after"]).lower()
    assert "locked" in str(observed["child_register"]).lower()
    rows = [(r.spec_hash[:1], r.trial_index) for r in reg.list()]
    assert rows == [("b", 1), ("d", 2)]
    with sqlite3.connect(db_path) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    db.close()


@pytest.mark.parametrize("mask", [0o022, 0o077])
def test_registry_creates_database_with_0600_regardless_of_umask(
    tmp_path: Path, mask: int
) -> None:
    """N8: ExperimentRegistry enforces 0600 permissions explicitly on newly created SQLite files."""
    old_mask = os.umask(mask)
    try:
        db_path = tmp_path / f"reg_{mask:o}.sqlite"
        ExperimentRegistry(db_path).register(
            dataset_manifest_hash="a" * 64,
            spec_hash="b" * 64,
            split_config={},
            metrics_summary={},
        )
    finally:
        os.umask(old_mask)
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
