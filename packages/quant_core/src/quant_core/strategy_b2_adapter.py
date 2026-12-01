"""Exact legacy B2_TREND_SETUP_V1@1 adapter preserving frozen Engine, Journal, and replay.

Delegates directly to frozen Engine, Journal, CoreJournalReader, and cli.replay
without rewriting B2 cards, card IDs, episode IDs, risk math, or decision.sqlite DDL.
Never migrates or modifies existing decision.sqlite schema in place.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .admission import CausalAdapter
from .cli import ReplayJournal
from .cli import replay as legacy_cli_replay
from .engine_v1 import Engine, MarketSnapshotAdapter
from .engine_v1 import active as legacy_active_card
from .journal import APP_ID as B2_APP_ID
from .journal import SCHEMA as B2_SCHEMA
from .journal import Journal
from .model import (
    DEFAULT_POLICY,
    DecisionError,
    Policy,
)
from .model import (
    STRATEGY as B2_STRATEGY_ID,
)
from .model import (
    digest as b2_digest,
)
from .model import (
    encode as b2_encode,
)
from .reader import CoreJournalReader
from .strategy_contracts import (
    ACTIVE_EPISODE_STATES,
    DataRequirements,
    StrategyContractError,
    StrategyEvaluationInput,
    StrategyEvaluationOutput,
    StrategySpec,
    canonical_sha256,
    require_contract,
)

B2_VERSION = "1"
B2_SYMBOLS: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
B2_RAW_FRAMES: tuple[str, ...] = ("5m", "15m", "1h", "4h", "1d")

# Frozen B2 kernel & journal modules pinned into B2_TREND_SETUP_V1@1 code/dependency identity.
B2_DEPENDENCY_FILES: tuple[str, ...] = (
    "model.py",
    "strategy_v1.py",
    "risk_v1.py",
    "engine_v1.py",
    "journal.py",
    "reader.py",
    "admission.py",
    "strategy_b2_adapter.py",
)

_CORE_DIR = Path(__file__).resolve().parent


def compute_core_file_digests(filenames: tuple[str, ...]) -> dict[str, str]:
    """Compute exact SHA-256 digests over immutable source files under quant_core."""
    digests: dict[str, str] = {}
    for name in sorted(filenames):
        path = _CORE_DIR / name
        if not path.is_file():
            raise StrategyContractError("CODE_ARTIFACT_MISSING", name)
        digests[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digests


def compute_b2_dependency_digests() -> dict[str, str]:
    return compute_core_file_digests(B2_DEPENDENCY_FILES)


def compute_b2_code_sha256(dependency_digests: Mapping[str, str] | None = None) -> str:
    digests = dict(dependency_digests) if dependency_digests is not None else compute_b2_dependency_digests()
    return canonical_sha256(
        {
            "strategy_id": B2_STRATEGY_ID,
            "version": B2_VERSION,
            "files": [[name, digests[name]] for name in sorted(digests)],
        }
    )


B2_DATA_REQUIREMENTS = DataRequirements(
    symbols=B2_SYMBOLS,
    raw_frames=B2_RAW_FRAMES,
    derived_frames=(),
    warmup_bars={"5m": 32, "15m": 32, "1h": 32, "4h": 32, "1d": 32},
    decision_cadence="5m",
    cadence_offset_ms=0,
    requires_funding=True,
    min_funding_points=1,
    requires_oi=True,
    requires_oi_unit_cert=False,
    min_oi_points=1,
    requires_fast_context=True,
)


def build_b2_strategy_spec() -> StrategySpec:
    deps = compute_b2_dependency_digests()
    return StrategySpec(
        strategy_id=B2_STRATEGY_ID,
        version=B2_VERSION,
        parameters=DEFAULT_POLICY.data(),
        data_requirements=B2_DATA_REQUIREMENTS,
        governance_ceiling="ELIGIBLE_ALLOWED",
        code_sha256=compute_b2_code_sha256(deps),
        dependency_digests=deps,
        description="Frozen Baseline B2_TREND_SETUP_V1@1 delegating verbatim to Engine and decision.sqlite.",
    )


B2_STRATEGY_SPEC: StrategySpec = build_b2_strategy_spec()


class LegacyB2Adapter:
    """Thin exact wrapper around frozen Engine + Journal + CoreJournalReader.

    Preserves 100% byte parity with legacy B2 cards, IDs, event chains, replay,
    and decision.sqlite DDL.
    """

    def __init__(self, spec: StrategySpec = B2_STRATEGY_SPEC) -> None:
        require_contract(
            spec.strategy_id == B2_STRATEGY_ID and spec.version == B2_VERSION,
            "INVALID_B2_SPEC",
            f"{spec.strategy_id}@{spec.version}",
        )
        require_contract(
            spec.spec_sha256 == B2_STRATEGY_SPEC.spec_sha256
            and spec.code_sha256 == B2_STRATEGY_SPEC.code_sha256,
            "B2_SPEC_PIN_DRIFT",
        )
        self._spec = spec

    @property
    def spec(self) -> StrategySpec:
        return self._spec

    def evaluate_cycle(self, eval_input: StrategyEvaluationInput) -> StrategyEvaluationOutput:
        """Protocol surface guard: legacy B2 MUST execute via evaluate_legacy() to preserve exact Engine/Journal."""
        raise StrategyContractError(
            "B2_REQUIRES_EXACT_LEGACY_ENGINE_DELEGATION",
            f"Use LegacyB2Adapter.evaluate_legacy for {eval_input.symbol} at {eval_input.cycle_ms}",
        )

    @staticmethod
    def verify_legacy_journal_schema(journal_path: Path) -> dict[str, Any]:
        """Verify an existing decision.sqlite matches frozen B2_APP_ID, user_version=1, and byte-exact DDL."""
        reader = CoreJournalReader(journal_path)
        reader.refresh()
        conn = sqlite3.connect(journal_path.resolve().as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            app_id = int(conn.execute("PRAGMA application_id").fetchone()[0])
            user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            policy_json = CoreJournalReader.schema(conn)
            ddl = {
                row["name"]: row["sql"]
                for row in conn.execute(
                    "SELECT name, sql FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%' ORDER BY name"
                ).fetchall()
            }
        finally:
            conn.close()
        require_contract(app_id == B2_APP_ID and user_version == 1, "B2_SCHEMA_IDENTITY_MISMATCH")
        return {
            "application_id": app_id,
            "user_version": user_version,
            "policy_sha256": b2_digest(policy_json),
            "ddl_sha256": canonical_sha256(ddl),
            "schema_statements_count": len(B2_SCHEMA),
            "verified_cards": len(reader.cards()),
            "verified_events": len(reader.events()),
        }

    def has_active_episode(self, journal: Journal, symbol: str) -> dict[str, Any] | None:
        """Return the active non-terminal B2 card for symbol from decision.sqlite, if any."""
        with journal.connect(write=False) as db:
            prior = legacy_active_card(db, symbol)
        if prior is None:
            return None
        if prior.get("episode_state") in ACTIVE_EPISODE_STATES:
            return prior
        return None

    def evaluate_legacy(
        self,
        symbol: str,
        *,
        adapter: MarketSnapshotAdapter,
        journal: Journal,
        policy: Policy = DEFAULT_POLICY,
        scan: int | None = None,
        as_of_ms: int | None = None,
        reprice_minutes: int | None = None,
        episode_id: str | None = None,
        before_commit: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Delegate directly to frozen Engine.evaluate() with zero card/ID/risk rewrite."""
        require_contract(policy == DEFAULT_POLICY, "B2_POLICY_MUTATION_FORBIDDEN")
        require_contract(journal.policy_json == b2_encode(policy.data()), "JOURNAL_POLICY_CONFLICT")
        engine = Engine(adapter, journal, policy)
        return engine.evaluate(
            symbol,
            scan=scan,
            as_of_ms=as_of_ms,
            reprice_minutes=reprice_minutes,
            episode_id=episode_id,
            before_commit=before_commit,
        )

    def evaluate_legacy_drain(
        self,
        symbol: str,
        *,
        adapter: MarketSnapshotAdapter,
        journal: Journal,
        policy: Policy = DEFAULT_POLICY,
        scan: int | None = None,
        as_of_ms: int | None = None,
        before_commit: Callable[[], None] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """In DRAIN_ONLY, only evaluate an existing open B2 episode; never open a new one."""
        active = self.has_active_episode(journal, symbol)
        if active is None:
            return None, "DRAINED_NO_ACTIVE_EPISODE"
        card = self.evaluate_legacy(
            symbol,
            adapter=adapter,
            journal=journal,
            policy=policy,
            scan=scan,
            as_of_ms=as_of_ms,
            before_commit=before_commit,
        )
        state = card.get("episode_state")
        if state in ACTIVE_EPISODE_STATES:
            return card, "DRAINING_ACTIVE"
        return card, "DRAINED_TERMINAL"

    @staticmethod
    def replay_legacy(
        evidence_db: Path,
        journal_path: Path,
        *,
        card_id: str | None = None,
        symbol: str | None = None,
    ) -> dict[str, Any]:
        """Verify legacy B2 journal via CoreJournalReader and exact frozen cli.replay()."""
        reader = CoreJournalReader(journal_path)
        reader.refresh()
        return legacy_cli_replay(evidence_db.parent, reader, card_id, symbol)

    @staticmethod
    def replay_legacy_with_adapter(
        adapter: MarketSnapshotAdapter,
        journal_path: Path,
        *,
        card_id: str | None = None,
        symbol: str | None = None,
    ) -> dict[str, Any]:
        """Exact frozen ReplayJournal + Engine replay using any MarketSnapshotAdapter."""
        reader = CoreJournalReader(journal_path)
        history = reader.cards(symbol=symbol)
        target = reader.card(card_id) if card_id else (history[-1] if history else None)
        if target is None:
            raise DecisionError("CARD_UNKNOWN")
        replay_journal = ReplayJournal()
        engine = Engine(adapter, replay_journal)
        expected_time = target["evaluated_ms"]
        replayed = 0
        try:
            for expected in reader.cards(symbol=target["symbol"], as_of_ms=expected_time):
                receipt = expected["evaluation_receipt"] or {}
                reprice = expected["reprice"] or {}
                rebuilt = engine.evaluate(
                    expected["symbol"],
                    scan=receipt.get("source_scan_id"),
                    as_of_ms=expected["evaluated_ms"],
                    reprice_minutes=reprice.get("requested_delay_minutes"),
                    episode_id=expected["episode_id"] if reprice else None,
                )
                ignore_recorded = ("journal_recorded_wall_ms",)
                lhs = {k: v for k, v in rebuilt.items() if k not in ignore_recorded}
                rhs = {k: v for k, v in expected.items() if k not in ignore_recorded}
                if lhs != rhs:
                    raise DecisionError("REPLAY_DIVERGENCE")
                replayed += 1
        finally:
            replay_journal.db.close()
        return {
            "card_id": target["card_id"],
            "symbol": target["symbol"],
            "status": "REPLAY_MATCH",
            "replayed_cards": replayed,
        }


def _thaw_for_b2_encode(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _thaw_for_b2_encode(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw_for_b2_encode(item) for item in value]
    return value


def verify_b2_byte_parity(
    direct_card: Mapping[str, Any],
    adapter_card: Mapping[str, Any],
    *,
    ignore_recorded_wall_ms: bool = True,
) -> dict[str, Any]:
    """Compare direct frozen Engine card vs LegacyB2Adapter card for normalized and raw byte parity.

    - ``normalized_byte_parity`` excludes wall-clock ``journal_recorded_wall_ms``.
    - ``raw_byte_parity`` compares 100% full raw bytes including ``journal_recorded_wall_ms``
      (used with fixed-clock parity verification).
    """
    direct_raw_obj = {k: _thaw_for_b2_encode(v) for k, v in direct_card.items()}
    adapter_raw_obj = {k: _thaw_for_b2_encode(v) for k, v in adapter_card.items()}
    raw_direct_bytes = b2_encode(direct_raw_obj).encode("utf-8")
    raw_adapter_bytes = b2_encode(adapter_raw_obj).encode("utf-8")
    raw_direct_sha = hashlib.sha256(raw_direct_bytes).hexdigest()
    raw_adapter_sha = hashlib.sha256(raw_adapter_bytes).hexdigest()

    norm_skip = {"journal_recorded_wall_ms"}
    direct_norm_obj = {k: v for k, v in direct_raw_obj.items() if k not in norm_skip}
    adapter_norm_obj = {k: v for k, v in adapter_raw_obj.items() if k not in norm_skip}
    norm_direct_bytes = b2_encode(direct_norm_obj).encode("utf-8")
    norm_adapter_bytes = b2_encode(adapter_norm_obj).encode("utf-8")
    norm_direct_sha = hashlib.sha256(norm_direct_bytes).hexdigest()
    norm_adapter_sha = hashlib.sha256(norm_adapter_bytes).hexdigest()

    identity_match = (
        direct_card.get("card_id") == adapter_card.get("card_id")
        and direct_card.get("episode_id") == adapter_card.get("episode_id")
        and direct_card.get("market_status") == adapter_card.get("market_status")
        and direct_card.get("episode_state") == adapter_card.get("episode_state")
    )
    normalized_match = (norm_direct_bytes == norm_adapter_bytes) and identity_match
    raw_match = (raw_direct_bytes == raw_adapter_bytes) and identity_match

    if ignore_recorded_wall_ms:
        return {
            "parity_mode": "NORMALIZED_EXCLUDING_WALL_MS",
            "normalized_byte_parity": normalized_match,
            "raw_byte_parity": raw_match,
            "card_id": adapter_card.get("card_id"),
            "episode_id": adapter_card.get("episode_id"),
            "market_status": adapter_card.get("market_status"),
            "episode_state": adapter_card.get("episode_state"),
            "direct_bytes_len": len(norm_direct_bytes),
            "adapter_bytes_len": len(norm_adapter_bytes),
            "direct_sha256": norm_direct_sha,
            "adapter_sha256": norm_adapter_sha,
            "ignored_fields": ["journal_recorded_wall_ms"],
        }
    return {
        "parity_mode": "FULL_RAW_FIXED_CLOCK",
        "raw_byte_parity": raw_match,
        "normalized_byte_parity": normalized_match,
        "card_id": adapter_card.get("card_id"),
        "episode_id": adapter_card.get("episode_id"),
        "market_status": adapter_card.get("market_status"),
        "episode_state": adapter_card.get("episode_state"),
        "direct_bytes_len": len(raw_direct_bytes),
        "adapter_bytes_len": len(raw_adapter_bytes),
        "direct_sha256": raw_direct_sha,
        "adapter_sha256": raw_adapter_sha,
        "ignored_fields": [],
    }


def open_legacy_causal_adapter(evidence_db: Path, *, lineage_origin: str | None = None) -> CausalAdapter:
    return CausalAdapter(evidence_db, lineage_origin=lineage_origin)
