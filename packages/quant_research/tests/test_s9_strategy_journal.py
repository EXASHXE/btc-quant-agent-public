"""S9-A03 & S9-A04: Legacy B2 byte parity and separate versioned Journal V2 tests."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from quant_research.strategy_lab.strategy_catalog import (
    DEFAULT_STRATEGY_CATALOG,
    SYNTHETIC_NOOP_SPEC,
    CatalogEntry,
    compute_synthetic_code_sha256,
)
from quant_research.strategy_lab.strategy_journal_v2 import (
    CYCLE_RECEIPT_V2_APP_ID,
    CYCLE_RECEIPT_V2_SCHEMA,
    CYCLE_RECEIPT_V2_USER_VERSION,
    DEDUP_SCOPE_IN_PROCESS,
    JOURNAL_V2_APP_ID,
    JOURNAL_V2_USER_VERSION,
    CycleReceiptReaderV2,
    CycleReceiptStoreV2,
    JournalV2Error,
    StrategyJournalV2,
    StrategyJournalV2Reader,
    compute_cycle_logical_publication_id,
    compute_v2_episode_id,
    cycle_receipt_store_path,
    replay_journal_v2,
    strategy_journal_path,
)
from quant_research.strategy_lab.strategy_selection import (
    FINAL_PUBLICATION_GUARD_SCHEMA,
    RECOVERY_IDENTITY_SCHEMA,
    ActiveSelectionSnapshot,
    ValidatedSelectionBundle,
    build_cycle_boundary_identity,
    default_b2_selection,
)

from quant_core import engine_v1
from quant_core.admission import CausalAdapter
from quant_core.cli import offline_scope
from quant_core.collector import ORIGIN_FIXTURE, collect
from quant_core.engine_v1 import Engine
from quant_core.fixtures import VENUE_START_MS, FixtureClock, FixtureTransport
from quant_core.journal import APP_ID as B2_APP_ID
from quant_core.journal import Journal
from quant_core.model import DEFAULT_POLICY, Bar, DecisionError, Market
from quant_core.model import encode as b2_encode
from quant_core.reader import CoreJournalReader
from quant_core.strategy_b2_adapter import (
    B2_STRATEGY_SPEC,
    LegacyB2Adapter,
    verify_b2_byte_parity,
)
from quant_core.strategy_contracts import (
    DataRequirements,
    StrategyEvaluationInput,
    StrategyEvaluationOutput,
    StrategySpec,
    canonical_sha256,
)
from quant_transport.budget import BudgetLedger


@dataclass(frozen=True)
class _SyntheticBar:
    symbol: str
    frame: str
    open_ms: int
    close_ms: int
    available_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


def _make_bar(symbol: str, frame: str, open_ms: int, width_ms: int, price: str) -> _SyntheticBar:
    p = Decimal(price)
    return _SyntheticBar(
        symbol=symbol,
        frame=frame,
        open_ms=open_ms,
        close_ms=open_ms + width_ms,
        available_ms=open_ms + width_ms,
        open=p,
        high=p + Decimal(5),
        low=p - Decimal(5),
        close=p + Decimal(1),
        volume=Decimal(100),
    )


def _make_eval_input(
    *,
    symbol: str,
    cycle_ms: int,
    bar_cutoff_ms: int | None = None,
    price: str = "100000",
    prior_card: dict[str, Any] | None = None,
    drain_only: bool = False,
    evidence_lane: str = "SYNTHETIC_QA_ONLY",
    pub_tag: str = "pub-1",
) -> StrategyEvaluationInput:
    cutoff = cycle_ms if bar_cutoff_ms is None else bar_cutoff_ms
    b15 = _make_bar(symbol, "15m", cutoff - 900_000, 900_000, price)
    pub_sha = canonical_sha256({"pub": pub_tag, "symbol": symbol, "cutoff": cutoff, "price": price})
    gen_id = canonical_sha256({"gen": pub_sha, "cycle_ms": cycle_ms})
    return StrategyEvaluationInput(
        generation_id=gen_id,
        cycle_ms=cycle_ms,
        bar_cutoff_ms=cutoff,
        symbol=symbol,
        evidence_lane=evidence_lane,
        source_origin="OFFLINE_FIXTURE_V2",
        source_publication_sha256=pub_sha,
        bars={"15m": (b15,)},
        funding=(),
        oi=(),
        context={"synthetic": True},
        prior_card=prior_card,
        drain_only=drain_only,
    )


class _LifecycleSyntheticStrategy:
    """Deterministic multi-step episode strategy (CANDIDATE -> TRIGGERED -> EXECUTABLE -> EXPIRED)."""

    def __init__(self, spec: StrategySpec) -> None:
        self._spec = spec

    @property
    def spec(self) -> StrategySpec:
        return self._spec

    def evaluate_cycle(self, eval_input: StrategyEvaluationInput) -> StrategyEvaluationOutput:
        close_px = eval_input.bars["15m"][-1].close
        prior = eval_input.prior_card
        prior_state = prior["episode_state"] if prior else None

        if prior is None or prior_state in {"INVALID", "EXPIRED"}:
            if eval_input.drain_only:
                return StrategyEvaluationOutput(
                    market_status="NO_SETUP",
                    reasons=("DRAIN_NO_NEW_EPISODE",),
                    diagnostics={"close": close_px, "drain_only": True},
                )
            group_id = f"{eval_input.symbol}-{eval_input.cycle_ms}"
            ep_id = compute_v2_episode_id(
                strategy_id=self._spec.strategy_id,
                strategy_version=self._spec.version,
                spec_sha256=self._spec.spec_sha256,
                code_sha256=self._spec.code_sha256,
                observation_mode="SHADOW_OBSERVATION"
                if self._spec.governance_ceiling == "SHADOW_ONLY"
                else "ELIGIBLE",
                symbol=eval_input.symbol,
                group_id=group_id,
                opened_ms=eval_input.cycle_ms,
            )
            ep = {
                "episode_id": ep_id,
                "group_id": group_id,
                "symbol": eval_input.symbol,
                "strategy_id": self._spec.strategy_id,
                "strategy_version": self._spec.version,
                "spec_sha256": self._spec.spec_sha256,
                "code_sha256": self._spec.code_sha256,
                "direction": "LONG",
                "opened_ms": eval_input.cycle_ms,
                "expires_at_ms": eval_input.cycle_ms + 2_700_000,
                "entry_ref": close_px,
            }
            return StrategyEvaluationOutput(
                market_status="WATCH",
                episode_id=ep_id,
                episode_state="CANDIDATE",
                episode=ep,
                reasons=("SYNTHETIC_CANDIDATE_OPENED",),
                diagnostics={"close": close_px},
                events=(("CANDIDATE", {"group_id": group_id}),),
            )

        ep = dict(prior["episode"])
        ep_id = ep["episode_id"]
        if eval_input.cycle_ms >= ep["expires_at_ms"]:
            return StrategyEvaluationOutput(
                market_status="EXPIRED",
                episode_id=ep_id,
                episode_state="EXPIRED",
                episode=ep,
                reasons=("EPISODE_EXPIRED",),
                diagnostics={"close": close_px},
                events=(("EXPIRED", {"expires_at_ms": ep["expires_at_ms"]}),),
            )
        if prior_state == "CANDIDATE":
            return StrategyEvaluationOutput(
                market_status="WATCH",
                episode_id=ep_id,
                episode_state="TRIGGERED",
                episode=ep,
                reasons=("SYNTHETIC_TRIGGERED",),
                diagnostics={"close": close_px},
                events=(("TRIGGER", {"close": close_px}),),
            )
        return StrategyEvaluationOutput(
            market_status="EXECUTABLE",
            episode_id=ep_id,
            episode_state="EXECUTABLE",
            episode=ep,
            reasons=("SYNTHETIC_EXECUTABLE",),
            diagnostics={"close": close_px},
            events=(("EXECUTABLE", {"close": close_px}),),
        )


def _make_synthetic_spec(
    strategy_id: str,
    version: str = "1",
    *,
    ceiling: str = "SHADOW_ONLY",
    param_tag: str = "p1",
    code_label: str | None = None,
) -> StrategySpec:
    label = code_label or f"{strategy_id}@{version}:{param_tag}"
    code_sha = compute_synthetic_code_sha256(label)
    return StrategySpec(
        strategy_id=strategy_id,
        version=version,
        parameters={"tag": param_tag, "threshold": Decimal("1.5")},
        data_requirements=DataRequirements(
            symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
            raw_frames=("15m",),
            warmup_bars={"15m": 1},
            decision_cadence="15m",
        ),
        governance_ceiling=ceiling,
        code_sha256=code_sha,
        dependency_digests={"synthetic_impl": code_sha},
        description=f"Synthetic test strategy {strategy_id}@{version}",
    )


def _private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def test_s9_a03_b2_adapter_exact_byte_parity_ids_ddl_and_replay(tmp_path: Path) -> None:
    """S9-A03: LegacyB2Adapter preserves exact B2 card bytes, IDs, events, DDL, and replay."""
    direct_state = _private_dir(tmp_path / "direct_state")
    adapter_state = _private_dir(tmp_path / "adapter_state")

    clock = FixtureClock(VENUE_START_MS)
    evidence_path = direct_state / "market_evidence.sqlite"
    ledger = BudgetLedger(evidence_path, clock=clock, boot="s9-b2-parity")
    pub1 = collect(ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock), origin=ORIGIN_FIXTURE)
    clock.advance(900_000)
    pub2 = collect(ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock), origin=ORIGIN_FIXTURE)

    # Copy exact evidence store read-only into adapter_state so both share identical evidence bytes.
    adapter_evidence = adapter_state / "market_evidence.sqlite"
    adapter_evidence.write_bytes(evidence_path.read_bytes())
    adapter_evidence.chmod(0o600)

    # Use a single evidence path for both adapters so source_lineage digest is also byte-identical.
    direct_journal = Journal(direct_state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    adapter_journal = Journal(adapter_state / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    direct_engine = Engine(CausalAdapter(evidence_path, lineage_origin=ORIGIN_FIXTURE), direct_journal)
    b2_adapter = LegacyB2Adapter(B2_STRATEGY_SPEC)
    shared_causal = CausalAdapter(evidence_path, lineage_origin=ORIGIN_FIXTURE)

    for pub in (pub1, pub2):
        for symbol in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
            c_direct = direct_engine.evaluate(symbol, scan=pub["scan"])
            c_adapter = b2_adapter.evaluate_legacy(
                symbol, adapter=shared_causal, journal=adapter_journal, scan=pub["scan"]
            )
            parity = verify_b2_byte_parity(c_direct, c_adapter)
            assert parity["parity_mode"] == "NORMALIZED_EXCLUDING_WALL_MS"
            assert parity["normalized_byte_parity"] is True, parity
            assert c_direct["card_id"] == c_adapter["card_id"]
            assert c_direct["episode_id"] == c_adapter["episode_id"]

    # Verify identical SQLite schema, APP_ID=0x51423244, user_version=1, and CoreJournalReader parity.
    direct_schema = LegacyB2Adapter.verify_legacy_journal_schema(direct_state / "decision.sqlite")
    adapter_schema = LegacyB2Adapter.verify_legacy_journal_schema(adapter_state / "decision.sqlite")
    assert direct_schema["application_id"] == B2_APP_ID
    assert direct_schema["user_version"] == 1
    assert direct_schema == adapter_schema

    # Verify exact frozen replay passes for all symbols.
    for symbol in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        rep = LegacyB2Adapter.replay_legacy_with_adapter(
            CausalAdapter(evidence_path), adapter_state / "decision.sqlite", symbol=symbol
        )
        assert rep["status"] == "REPLAY_MATCH"
        assert rep["replayed_cards"] == 2

    # Also verify B2 adapter byte parity with active CANDIDATE -> TRIGGERED -> EXECUTABLE episodes
    # using a deterministic in-memory MarketSnapshotAdapter wrapping the oracle B2 fixture.
    from quant_personal_decision_b2.adapter import MarketSnapshotAdapter as OracleAdapter
    from quant_personal_decision_b2.fixtures import (
        AFTER_TRIGGER,
        INITIAL,
        PULLBACK,
        FabricatedMarket,
    )

    oracle_src = FabricatedMarket(tmp_path / "oracle_src.sqlite", PULLBACK, "LONG")
    oracle_src.scan(INITIAL)
    oracle_src.scan(AFTER_TRIGGER, "inside")
    oracle_adapter = OracleAdapter(oracle_src.path, "fixture")

    class _CoreMarketShim:
        def read(self, symbol: str, *, scan: int | None = None, as_of_ms: int | None = None) -> Market:
            m = oracle_adapter.read(symbol, scan=scan, as_of_ms=as_of_ms)
            bars = {
                frame: tuple(
                    Bar(b.open_ms, b.end_ms, b.open, b.high, b.low, b.close, b.volume, b.source)
                    for b in seq
                )
                for frame, seq in m.bars.items()
            }
            return Market(m.symbol, m.evaluated_ms, m.cutoff_ms, m.source, bars, m.context, m.warm)

        def rejected_reference(self, *, scan: int | None, as_of_ms: int | None) -> dict[str, Any] | None:
            return None

    shim = _CoreMarketShim()
    j_direct_ep = Journal(tmp_path / "ep_direct.sqlite", create=True, policy=DEFAULT_POLICY)
    j_adapt_ep = Journal(tmp_path / "ep_adapt.sqlite", create=True, policy=DEFAULT_POLICY)
    eng_direct_ep = Engine(shim, j_direct_ep)

    w_direct = eng_direct_ep.evaluate("BTCUSDT", scan=1)
    w_adapt = b2_adapter.evaluate_legacy("BTCUSDT", adapter=shim, journal=j_adapt_ep, scan=1)
    assert w_direct["market_status"] == "WATCH"
    assert w_direct["episode_state"] == "CANDIDATE"
    assert verify_b2_byte_parity(w_direct, w_adapt)["normalized_byte_parity"] is True

    e_direct = eng_direct_ep.evaluate("BTCUSDT", scan=2)
    e_adapt = b2_adapter.evaluate_legacy("BTCUSDT", adapter=shim, journal=j_adapt_ep, scan=2)
    assert e_direct["market_status"] == "EXECUTABLE"
    assert e_direct["episode_state"] == "EXECUTABLE"
    assert verify_b2_byte_parity(e_direct, e_adapt)["normalized_byte_parity"] is True

    # Exact replay of active episode journal.
    ep_replay = LegacyB2Adapter.replay_legacy_with_adapter(shim, tmp_path / "ep_adapt.sqlite", symbol="BTCUSDT")
    assert ep_replay["status"] == "REPLAY_MATCH"
    assert ep_replay["replayed_cards"] == 2
    assert b2_encode({k: v for k, v in e_direct.items() if k != "journal_recorded_wall_ms"}) == b2_encode(
        {k: v for k, v in e_adapt.items() if k != "journal_recorded_wall_ms"}
    )

    # Verify LegacyB2Adapter.evaluate_legacy_drain: never opens new episodes on empty journal,
    # and drains an existing active B2 episode without altering decision.sqlite DDL.
    empty_drain_j = Journal(tmp_path / "b2_drain_empty.sqlite", create=True, policy=DEFAULT_POLICY)
    drained_none, drain_status = b2_adapter.evaluate_legacy_drain(
        "BTCUSDT", adapter=shim, journal=empty_drain_j, scan=1
    )
    assert drained_none is None and drain_status == "DRAINED_NO_ACTIVE_EPISODE"
    assert CoreJournalReader(tmp_path / "b2_drain_empty.sqlite").cards() == []

    active_drain_j = Journal(tmp_path / "b2_drain_active.sqlite", create=True, policy=DEFAULT_POLICY)
    opened_card = b2_adapter.evaluate_legacy("BTCUSDT", adapter=shim, journal=active_drain_j, scan=1)
    assert opened_card["episode_state"] == "CANDIDATE"
    drained_card, drain_status_2 = b2_adapter.evaluate_legacy_drain(
        "BTCUSDT", adapter=shim, journal=active_drain_j, scan=2
    )
    assert drained_card is not None and drain_status_2 == "DRAINING_ACTIVE"
    assert drained_card["episode_id"] == opened_card["episode_id"]
    assert LegacyB2Adapter.verify_legacy_journal_schema(tmp_path / "b2_drain_active.sqlite")["application_id"] == B2_APP_ID


def test_s9_f04_b2_fixed_clock_full_raw_byte_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S9-F04: Under a fixed wall clock, LegacyB2Adapter achieves 100% raw byte parity including journal_recorded_wall_ms."""
    fixed_ns = 1_735_689_720_500_000_000
    monkeypatch.setattr(engine_v1.time, "time_ns", lambda: fixed_ns)

    direct_dir = _private_dir(tmp_path / "fixed_direct")
    adapter_dir = _private_dir(tmp_path / "fixed_adapter")

    clock = FixtureClock(VENUE_START_MS)
    ev_path = direct_dir / "market_evidence.sqlite"
    ledger = BudgetLedger(ev_path, clock=clock, boot="s9-f04-raw")
    pub = collect(ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock), origin=ORIGIN_FIXTURE)

    j_direct = Journal(direct_dir / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    j_adapt = Journal(adapter_dir / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    eng = Engine(CausalAdapter(ev_path, lineage_origin=ORIGIN_FIXTURE), j_direct)
    b2 = LegacyB2Adapter(B2_STRATEGY_SPEC)
    shared_causal = CausalAdapter(ev_path, lineage_origin=ORIGIN_FIXTURE)

    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        c_dir = eng.evaluate(sym, scan=pub["scan"])
        c_adp = b2.evaluate_legacy(sym, adapter=shared_causal, journal=j_adapt, scan=pub["scan"])
        assert c_dir["journal_recorded_wall_ms"] == fixed_ns // 1_000_000
        assert c_adp["journal_recorded_wall_ms"] == fixed_ns // 1_000_000
        raw_parity = verify_b2_byte_parity(c_dir, c_adp, ignore_recorded_wall_ms=False)
        assert raw_parity["parity_mode"] == "FULL_RAW_FIXED_CLOCK"
        assert raw_parity["ignored_fields"] == []
        assert raw_parity["raw_byte_parity"] is True, raw_parity
        assert raw_parity["normalized_byte_parity"] is True
        assert b2_encode(c_dir).encode("utf-8") == b2_encode(c_adp).encode("utf-8")

    # Verify raw SQLite cards.payload and events hash chain are 100% byte-identical too.
    with sqlite3.connect(direct_dir / "decision.sqlite") as d_conn, sqlite3.connect(
        adapter_dir / "decision.sqlite"
    ) as a_conn:
        assert d_conn.execute("SELECT id, payload, payload_sha FROM cards ORDER BY id").fetchall() == a_conn.execute(
            "SELECT id, payload, payload_sha FROM cards ORDER BY id"
        ).fetchall()
        assert d_conn.execute(
            "SELECT seq, event_id, payload, prior_sha, sha FROM events ORDER BY seq"
        ).fetchall() == a_conn.execute(
            "SELECT seq, event_id, payload, prior_sha, sha FROM events ORDER BY seq"
        ).fetchall()


def test_s9_a04_v2_journal_distinct_app_id_ddl_private_path_and_cross_reader_rejection(
    tmp_path: Path,
) -> None:
    """S9-A04: Distinct APP_ID/version/DDL, private path, no operator alias, old reader unchanged."""
    shadow_root = _private_dir(tmp_path / "s9_shadow_root")
    ident = SYNTHETIC_NOOP_SPEC.identity("SHADOW_OBSERVATION")
    v2_path = strategy_journal_path(shadow_root, ident, lane="SHADOW")
    j2 = StrategyJournalV2(v2_path, spec=SYNTHETIC_NOOP_SPEC, lane="SHADOW", create=True)

    # Distinct APP_ID & user_version from legacy B2.
    assert JOURNAL_V2_APP_ID != B2_APP_ID
    assert JOURNAL_V2_USER_VERSION == 2
    with sqlite3.connect(v2_path) as conn:
        assert conn.execute("PRAGMA application_id").fetchone()[0] == JOURNAL_V2_APP_ID
        assert conn.execute("PRAGMA user_version").fetchone()[0] == JOURNAL_V2_USER_VERSION

    # File and directory permissions strictly private (0o700 / 0o600).
    assert (v2_path.parent.stat().st_mode & 0o077) == 0
    assert (v2_path.stat().st_mode & 0o077) == 0

    # Publish one card and verify StrategyJournalV2Reader passes while old CoreJournalReader rejects V2.
    ev_in = _make_eval_input(symbol="BTCUSDT", cycle_ms=1_735_689_600_000)
    out = StrategyEvaluationOutput(
        market_status="NO_SETUP",
        reasons=("SYNTHETIC_SHADOW_NOOP",),
        diagnostics={"ok": True},
    )
    j2.publish_evaluation(identity=ident, eval_input=ev_in, output=out)
    v2_reader = StrategyJournalV2Reader(v2_path)
    assert len(v2_reader.cards()) == 1

    with pytest.raises(DecisionError, match="JOURNAL_WRONG_SCHEMA"):
        CoreJournalReader(v2_path).refresh()

    # Verify StrategyJournalV2Reader rejects legacy B2 decision.sqlite.
    legacy_dir = _private_dir(tmp_path / "legacy_op")
    legacy_path = legacy_dir / "decision.sqlite"
    Journal(legacy_path, create=True, policy=DEFAULT_POLICY)
    with pytest.raises(JournalV2Error, match="JOURNAL_V2_FORBIDDEN_FILENAME"):
        StrategyJournalV2Reader(legacy_path)

    # Even if a legacy B2 journal is copied under a non-operator filename, V2 reader rejects APP_ID/schema.
    copied_b2 = _private_dir(tmp_path / "copied_b2") / "legacy_copy.sqlite"
    copied_b2.write_bytes(legacy_path.read_bytes())
    copied_b2.chmod(0o600)
    with pytest.raises(JournalV2Error, match="JOURNAL_V2_WRONG_SCHEMA"):
        StrategyJournalV2Reader(copied_b2).refresh()

    # Reject operator filenames and operator directory aliases (dir containing decision.sqlite).
    priv_dir = _private_dir(tmp_path / "priv_check")
    for bad_name in ("decision.sqlite", "market_evidence.sqlite", "bridge_outbox.sqlite", "recurrence.sqlite"):
        with pytest.raises(JournalV2Error, match="JOURNAL_V2_FORBIDDEN_FILENAME"):
            StrategyJournalV2(priv_dir / bad_name, spec=SYNTHETIC_NOOP_SPEC, lane="SHADOW", create=True)

    with pytest.raises(JournalV2Error, match="JOURNAL_V2_OPERATOR_ALIAS_FORBIDDEN"):
        StrategyJournalV2(legacy_dir / "shadow_alias.sqlite", spec=SYNTHETIC_NOOP_SPEC, lane="SHADOW", create=True)

    # Reject protected live path components.
    with pytest.raises(JournalV2Error, match="JOURNAL_V2_PROTECTED_PATH_FORBIDDEN"):
        StrategyJournalV2(
            tmp_path / ".quant-v080" / "shadow.sqlite", spec=SYNTHETIC_NOOP_SPEC, lane="SHADOW", create=True
        )

    # Reject non-private directory (0o755) and symlink.
    public_dir = tmp_path / "public_dir"
    public_dir.mkdir(mode=0o755)
    public_dir.chmod(0o755)
    with pytest.raises(JournalV2Error, match="JOURNAL_V2_DIR_PERMISSIONS"):
        StrategyJournalV2(public_dir / "s.sqlite", spec=SYNTHETIC_NOOP_SPEC, lane="SHADOW", create=True)

    sym_dir = _private_dir(tmp_path / "sym_dir")
    sym_link = sym_dir / "link.sqlite"
    os.symlink(v2_path, sym_link)
    with pytest.raises(JournalV2Error, match="JOURNAL_V2_FILE_PERMISSIONS"):
        StrategyJournalV2Reader(sym_link)


def test_s9_a04_multi_strategy_same_symbol_same_time_zero_collisions(tmp_path: Path) -> None:
    """S9-A04: Multiple strategies evaluating the exact same (symbol, as_of_ms) have zero collisions."""
    root = _private_dir(tmp_path / "multi_root")
    spec_a = _make_synthetic_spec("SYNTHETIC_ALPHA_V1", "1", ceiling="SHADOW_ONLY", param_tag="a1")
    spec_b = _make_synthetic_spec("SYNTHETIC_BETA_V1", "1", ceiling="SHADOW_ONLY", param_tag="b1")
    specs = (SYNTHETIC_NOOP_SPEC, spec_a, spec_b)
    ts = 1_735_689_600_000

    card_ids: set[str] = set()
    journal_paths: set[Path] = set()
    for spec in specs:
        ident = spec.identity("SHADOW_OBSERVATION")
        jpath = strategy_journal_path(root, ident, lane="SHADOW")
        assert jpath not in journal_paths
        journal_paths.add(jpath)
        journal = StrategyJournalV2(jpath, spec=spec, lane="SHADOW", create=True)
        ev_in = _make_eval_input(symbol="BTCUSDT", cycle_ms=ts)
        if spec.strategy_id == SYNTHETIC_NOOP_SPEC.strategy_id:
            out = StrategyEvaluationOutput(market_status="NO_SETUP", reasons=("SYNTHETIC_SHADOW_NOOP",))
        else:
            out = _LifecycleSyntheticStrategy(spec).evaluate_cycle(ev_in)
        card = journal.publish_evaluation(identity=ident, eval_input=ev_in, output=out)
        assert card["card_id"] not in card_ids
        card_ids.add(card["card_id"])

        reader = StrategyJournalV2Reader(jpath)
        assert len(reader.cards(symbol="BTCUSDT")) == 1
        assert reader.identity()["strategy_id"] == spec.strategy_id
        assert reader.identity()["spec_sha256"] == spec.spec_sha256

    assert len(card_ids) == 3
    assert len(journal_paths) == 3


def test_s9_a04_crash_before_commit_rollback_restart_and_idempotent_retry(tmp_path: Path) -> None:
    """S9-A04: Mid-transaction crash rolls back cleanly; restart recovers and idempotent retry succeeds."""
    root = _private_dir(tmp_path / "crash_root")
    spec = _make_synthetic_spec("SYNTHETIC_CRASH_V1", "1", ceiling="SHADOW_ONLY")
    ident = spec.identity("SHADOW_OBSERVATION")
    jpath = strategy_journal_path(root, ident, lane="SHADOW")
    journal = StrategyJournalV2(jpath, spec=spec, lane="SHADOW", create=True)
    strat = _LifecycleSyntheticStrategy(spec)

    t1 = 1_735_689_600_000
    t2 = t1 + 900_000
    in1 = _make_eval_input(symbol="BTCUSDT", cycle_ms=t1, pub_tag="t1")
    c1 = journal.publish_evaluation(identity=ident, eval_input=in1, output=strat.evaluate_cycle(in1))
    assert c1["episode_state"] == "CANDIDATE"

    # Simulate crash immediately before commit on tick 2.
    def _crash() -> None:
        raise RuntimeError("SIMULATED_CRASH_BEFORE_COMMIT")

    in2 = _make_eval_input(symbol="BTCUSDT", cycle_ms=t2, prior_card=c1, pub_tag="t2")
    with pytest.raises(RuntimeError, match="SIMULATED_CRASH_BEFORE_COMMIT"):
        journal.publish_evaluation(
            identity=ident, eval_input=in2, output=strat.evaluate_cycle(in2), before_commit=_crash
        )

    # Restart: fresh journal & independent reader verify ZERO partial rows from tick 2.
    reader_after_crash = StrategyJournalV2Reader(jpath)
    assert len(reader_after_crash.cards()) == 1
    assert reader_after_crash.cards()[0]["card_id"] == c1["card_id"]
    assert len(reader_after_crash.events()) == 2  # CANDIDATE + PUBLICATION

    # Retry tick 2 after restart -> commits cleanly.
    reopened = StrategyJournalV2(jpath, spec=spec, lane="SHADOW", create=False)
    prior_after_restart = reopened.active_card("BTCUSDT")
    assert prior_after_restart is not None and prior_after_restart["episode_id"] == c1["episode_id"]
    in2_retry = _make_eval_input(symbol="BTCUSDT", cycle_ms=t2, prior_card=prior_after_restart, pub_tag="t2")
    c2 = reopened.publish_evaluation(identity=ident, eval_input=in2_retry, output=strat.evaluate_cycle(in2_retry))
    assert c2["episode_state"] == "TRIGGERED"

    # Duplicate tick 2 retry -> exact idempotent return, zero extra rows.
    c2_dup = reopened.publish_evaluation(
        identity=ident, eval_input=in2_retry, output=strat.evaluate_cycle(in2_retry)
    )
    assert c2_dup == c2
    reader_final = StrategyJournalV2Reader(jpath)
    assert len(reader_final.cards()) == 2
    assert len(reader_final.events()) == 4


def test_s9_a04_rejects_corruption_incompatible_dup_future_wrong_mode_and_illegal_transitions(
    tmp_path: Path,
) -> None:
    """S9-A04: Fail-closed rejection of all integrity, causality, mode, and transition violations."""
    root = _private_dir(tmp_path / "reject_root")
    spec = _make_synthetic_spec("SYNTHETIC_REJECT_V1", "1", ceiling="SHADOW_ONLY")
    ident_shadow = spec.identity("SHADOW_OBSERVATION")
    ident_drain = spec.identity("DRAIN_ONLY")
    jpath = strategy_journal_path(root, ident_shadow, lane="SHADOW")
    journal = StrategyJournalV2(jpath, spec=spec, lane="SHADOW", create=True)
    strat = _LifecycleSyntheticStrategy(spec)

    t1 = 1_735_689_600_000
    in1 = _make_eval_input(symbol="BTCUSDT", cycle_ms=t1, pub_tag="p1")
    c1 = journal.publish_evaluation(identity=ident_shadow, eval_input=in1, output=strat.evaluate_cycle(in1))

    # 1. Incompatible duplicate at same (strategy, version, spec, symbol, as_of).
    in1_diff = _make_eval_input(symbol="BTCUSDT", cycle_ms=t1, price="100500", pub_tag="p1-mutated")
    with pytest.raises(JournalV2Error, match="JOURNAL_V2_INCOMPATIBLE_DUPLICATE"):
        journal.publish_evaluation(identity=ident_shadow, eval_input=in1_diff, output=strat.evaluate_cycle(in1_diff))

    # 2. Backdated evaluation.
    in_old = _make_eval_input(symbol="BTCUSDT", cycle_ms=t1 - 900_000, pub_tag="old")
    with pytest.raises(JournalV2Error, match="JOURNAL_V2_BACKDATED_EVALUATION"):
        journal.publish_evaluation(identity=ident_shadow, eval_input=in_old, output=strat.evaluate_cycle(in_old))

    # 3. Future evidence (bar close_ms > as_of_ms).
    future_bar = _make_bar("BTCUSDT", "15m", t1, 900_000, "101000")  # close_ms = t1 + 900_000 > t1
    in_future = StrategyEvaluationInput(
        generation_id=canonical_sha256({"future": True}),
        cycle_ms=t1 + 300_000,
        bar_cutoff_ms=t1 + 300_000,
        symbol="BTCUSDT",
        evidence_lane="SYNTHETIC_QA_ONLY",
        source_origin="OFFLINE_FIXTURE_V2",
        source_publication_sha256=canonical_sha256({"future_pub": True}),
        bars={"15m": (future_bar,)},
        funding=(),
        oi=(),
        context={},
    )
    with pytest.raises(JournalV2Error, match="JOURNAL_V2_FUTURE_EVIDENCE"):
        journal.publish_evaluation(
            identity=ident_shadow,
            eval_input=in_future,
            output=StrategyEvaluationOutput(market_status="NO_SETUP", reasons=("TEST",)),
        )

    # 4. Wrong mode: SHADOW_ONLY cannot construct ELIGIBLE identity; ELIGIBLE journal rejects SHADOW_OBSERVATION.
    with pytest.raises(Exception, match="STRATEGY_CEILING_VIOLATION"):
        spec.identity("ELIGIBLE")

    elig_spec = _make_synthetic_spec("SYNTHETIC_ELIG_MODE_V1", "1", ceiling="ELIGIBLE_ALLOWED")
    elig_path = strategy_journal_path(root, elig_spec.identity("ELIGIBLE"), lane="ELIGIBLE")
    elig_journal = StrategyJournalV2(elig_path, spec=elig_spec, lane="ELIGIBLE", create=True)
    with pytest.raises(JournalV2Error, match="JOURNAL_V2_MODE_VIOLATION"):
        elig_journal.publish_evaluation(
            identity=elig_spec.identity("SHADOW_OBSERVATION"),
            eval_input=in1,
            output=StrategyEvaluationOutput(market_status="NO_SETUP", reasons=("WRONG_MODE",)),
        )

    # SHADOW journal created for an ELIGIBLE_ALLOWED strategy still rejects ELIGIBLE mode cards!
    shadow_for_elig_path = strategy_journal_path(root, elig_spec.identity("SHADOW_OBSERVATION"), lane="SHADOW")
    shadow_for_elig_j = StrategyJournalV2(shadow_for_elig_path, spec=elig_spec, lane="SHADOW", create=True)
    with pytest.raises(JournalV2Error, match="JOURNAL_V2_MODE_VIOLATION"):
        shadow_for_elig_j.publish_evaluation(
            identity=elig_spec.identity("ELIGIBLE"),
            eval_input=in1,
            output=StrategyEvaluationOutput(market_status="NO_SETUP", reasons=("WRONG_MODE_SHADOW_DB",)),
        )

    # Episode immutability tamper attempt rejected before commit.
    tampered_ep = dict(c1["episode"])
    tampered_ep["direction"] = "SHORT"
    in_tamper_ep = _make_eval_input(symbol="BTCUSDT", cycle_ms=t1 + 450_000, prior_card=c1, pub_tag="tamper-ep")
    with pytest.raises(JournalV2Error, match="JOURNAL_V2_EPISODE_IMMUTABILITY_MISMATCH"):
        journal.publish_evaluation(
            identity=ident_shadow,
            eval_input=in_tamper_ep,
            output=StrategyEvaluationOutput(
                market_status="WATCH",
                episode_id=c1["episode_id"],
                episode_state="TRIGGERED",
                episode=tampered_ep,
                reasons=("TAMPER_EP",),
            ),
        )

    # 5. DRAIN_ONLY creating a brand new episode on ETHUSDT is forbidden.
    in_eth = _make_eval_input(symbol="ETHUSDT", cycle_ms=t1 + 900_000, drain_only=False, pub_tag="eth")
    new_ep_out = strat.evaluate_cycle(in_eth)
    assert new_ep_out.episode_id is not None
    with pytest.raises(JournalV2Error, match="JOURNAL_V2_DRAIN_NEW_EPISODE_FORBIDDEN"):
        journal.publish_evaluation(identity=ident_drain, eval_input=in_eth, output=new_ep_out)

    # 6. Transition BTCUSDT episode to terminal EXPIRED, then reject illegal revival to CANDIDATE.
    t_exp = c1["episode"]["expires_at_ms"]
    in_exp = _make_eval_input(symbol="BTCUSDT", cycle_ms=t_exp, prior_card=c1, pub_tag="exp")
    c_exp = journal.publish_evaluation(identity=ident_shadow, eval_input=in_exp, output=strat.evaluate_cycle(in_exp))
    assert c_exp["episode_state"] == "EXPIRED"

    in_revive = _make_eval_input(symbol="BTCUSDT", cycle_ms=t_exp + 900_000, prior_card=c_exp, pub_tag="rev")
    illegal_out = StrategyEvaluationOutput(
        market_status="WATCH",
        episode_id=c1["episode_id"],
        episode_state="CANDIDATE",
        episode=c1["episode"],
        reasons=("ILLEGAL_REVIVE",),
    )
    with pytest.raises(JournalV2Error, match="JOURNAL_V2_ILLEGAL_EPISODE_TRANSITION"):
        journal.publish_evaluation(identity=ident_shadow, eval_input=in_revive, output=illegal_out)

    # 7. Append-only triggers block UPDATE and DELETE directly in SQLite.
    with sqlite3.connect(jpath) as raw_conn:
        for table in ("identity", "episodes", "cards", "events"):
            with pytest.raises(sqlite3.IntegrityError, match="S9_V2_APPEND_ONLY"):
                raw_conn.execute(f"DELETE FROM {table}")

    # 8. Tampered corruption (drop trigger + mutate payload) fails closed in StrategyJournalV2Reader.
    corrupt_path = _private_dir(tmp_path / "corrupt_dir") / "tampered.sqlite"
    corrupt_path.write_bytes(jpath.read_bytes())
    corrupt_path.chmod(0o600)
    with sqlite3.connect(corrupt_path) as raw_conn:
        raw_conn.execute("DROP TRIGGER lock_v2_cards_UPDATE")
        raw_conn.execute("UPDATE cards SET market_status='EXECUTABLE' WHERE id=?", (c_exp["card_id"],))
        raw_conn.commit()
    with pytest.raises(JournalV2Error, match="JOURNAL_V2_WRONG_SCHEMA"):
        StrategyJournalV2Reader(corrupt_path).refresh()

    # Recreate trigger after payload tamper to test digest verification directly.
    with sqlite3.connect(corrupt_path) as raw_conn:
        raw_conn.execute(
            "CREATE TRIGGER lock_v2_cards_UPDATE BEFORE UPDATE ON cards "
            "BEGIN SELECT RAISE(ABORT,'S9_V2_APPEND_ONLY'); END"
        )
        raw_conn.commit()
    with pytest.raises(JournalV2Error, match="JOURNAL_V2_CARD_BINDING_MISMATCH"):
        StrategyJournalV2Reader(corrupt_path).refresh()


def test_s9_a04_v2_replay_match_mismatch_and_version_unavailable(tmp_path: Path) -> None:
    """S9-A04: Deterministic replay succeeds with retained code; fails on mismatch or missing version."""
    root = _private_dir(tmp_path / "replay_root")
    spec = _make_synthetic_spec("SYNTHETIC_REPLAY_V1", "1", ceiling="SHADOW_ONLY")
    entry = CatalogEntry(
        spec=spec,
        factory=lambda: _LifecycleSyntheticStrategy(spec),
        is_legacy_b2=False,
        is_synthetic_fixture=True,
    )
    catalog_with_replay = DEFAULT_STRATEGY_CATALOG.with_test_entries((entry,))
    ident = spec.identity("SHADOW_OBSERVATION")
    jpath = strategy_journal_path(root, ident, lane="SHADOW")
    journal = StrategyJournalV2(jpath, spec=spec, lane="SHADOW", create=True)
    strat = entry.instantiate()

    times = (1_735_689_600_000, 1_735_690_500_000, 1_735_691_400_000, 1_735_692_300_000)
    prices = ("100000", "100100", "100200", "100300")
    recorded_inputs: dict[int, tuple[str, str]] = {}
    prior = None
    for idx, (ts, px) in enumerate(zip(times, prices, strict=True)):
        tag = f"tick-{idx}"
        recorded_inputs[ts] = (px, tag)
        ev_in = _make_eval_input(symbol="BTCUSDT", cycle_ms=ts, price=px, prior_card=prior, pub_tag=tag)
        prior = journal.publish_evaluation(identity=ident, eval_input=ev_in, output=strat.evaluate_cycle(ev_in))

    assert prior is not None and prior["episode_state"] == "EXPIRED"

    def _provider(card: dict[str, Any], prior_card: dict[str, Any] | None) -> StrategyEvaluationInput:
        px, tag = recorded_inputs[card["evaluated_ms"]]
        return _make_eval_input(
            symbol=card["symbol"], cycle_ms=card["evaluated_ms"], price=px, prior_card=prior_card, pub_tag=tag
        )

    # 1. Exact replay passes.
    receipt = replay_journal_v2(jpath, input_provider=_provider, catalog=catalog_with_replay, symbol="BTCUSDT")
    assert receipt["status"] == "REPLAY_MATCH"
    assert receipt["replayed_cards"] == 4
    assert receipt["strategy_id"] == spec.strategy_id
    assert receipt["spec_sha256"] == spec.spec_sha256
    assert receipt["code_sha256"] == spec.code_sha256

    # 2. Divergent input fails closed with REPLAY_MISMATCH.
    def _tampered_provider(card: dict[str, Any], prior_card: dict[str, Any] | None) -> StrategyEvaluationInput:
        _px, tag = recorded_inputs[card["evaluated_ms"]]
        return _make_eval_input(
            symbol=card["symbol"],
            cycle_ms=card["evaluated_ms"],
            price="999999",  # diverges!
            prior_card=prior_card,
            pub_tag=tag,
        )

    with pytest.raises(JournalV2Error, match="REPLAY_MISMATCH"):
        replay_journal_v2(jpath, input_provider=_tampered_provider, catalog=catalog_with_replay, symbol="BTCUSDT")

    # 3. Missing strategy/version in catalog fails closed with REPLAY_VERSION_UNAVAILABLE.
    with pytest.raises(JournalV2Error, match="REPLAY_VERSION_UNAVAILABLE"):
        replay_journal_v2(jpath, input_provider=_provider, catalog=DEFAULT_STRATEGY_CATALOG, symbol="BTCUSDT")

    # 4. Retained strategy_id@version with changed code_sha256 also fails closed with REPLAY_VERSION_UNAVAILABLE.
    drifted_spec = _make_synthetic_spec(
        "SYNTHETIC_REPLAY_V1", "1", ceiling="SHADOW_ONLY", code_label="DRIFTED_CODE_V2"
    )
    drifted_catalog = DEFAULT_STRATEGY_CATALOG.with_test_entries(
        (
            CatalogEntry(
                spec=drifted_spec,
                factory=lambda: _LifecycleSyntheticStrategy(drifted_spec),
                is_legacy_b2=False,
                is_synthetic_fixture=True,
            ),
        )
    )
    with pytest.raises(JournalV2Error, match="REPLAY_VERSION_UNAVAILABLE"):
        replay_journal_v2(jpath, input_provider=_provider, catalog=drifted_catalog, symbol="BTCUSDT")


def test_e2_cycle_receipt_store_v2_append_only_hash_chain_idempotency_and_failure_modes(
    tmp_path: Path,
) -> None:
    """E2-A02: Separate append-only V2 cycle receipt store preserves frozen B2/V2 DDL and verifies hash chain."""
    shadow_root = _private_dir(tmp_path / "e2_receipt_root")
    store_path = cycle_receipt_store_path(shadow_root)
    store = CycleReceiptStoreV2(store_path, create=True)

    # Distinct APP_ID and user_version from frozen B2 (0x51423244) and StrategyJournalV2 (0x51533932).
    assert CYCLE_RECEIPT_V2_APP_ID not in {B2_APP_ID, JOURNAL_V2_APP_ID}
    assert CYCLE_RECEIPT_V2_USER_VERSION == 2
    assert (os.lstat(store_path).st_mode & 0o777) == 0o600
    assert (os.lstat(store_path.parent).st_mode & 0o777) == 0o700

    # Rejects operator directory containing decision.sqlite.
    op_dir = _private_dir(tmp_path / "operator_dir")
    (op_dir / "decision.sqlite").write_bytes(b"placeholder")
    (op_dir / "decision.sqlite").chmod(0o600)
    with pytest.raises(JournalV2Error, match="JOURNAL_V2_OPERATOR_ALIAS_FORBIDDEN"):
        CycleReceiptStoreV2(op_dir / "cycle_receipts_v2.sqlite", create=True)

    cycle_ms = 1_735_689_600_000
    gen_id = "1" * 64
    pub_sha = "2" * 64
    sel_default = default_b2_selection(DEFAULT_STRATEGY_CATALOG)
    snap = ActiveSelectionSnapshot(
        bundle=ValidatedSelectionBundle(selection=sel_default, approval=None, bound_file_digests={}),
        accepted_at_cycle_ms=cycle_ms,
        source_path=None,
        approval_path=None,
    )
    boundary = build_cycle_boundary_identity(
        snap,
        cycle_ms=cycle_ms,
        bar_cutoff_ms=cycle_ms,
        generation_id=gen_id,
        source_publication_sha256=pub_sha,
        evidence_lane="SYNTHETIC_QA_ONLY",
        source_origin="OFFLINE_FIXTURE_V2",
        planned_steps=(
            ("ELIGIBLE", B2_STRATEGY_SPEC.strategy_id, B2_STRATEGY_SPEC.version, "BTCUSDT"),
            ("ELIGIBLE", B2_STRATEGY_SPEC.strategy_id, B2_STRATEGY_SPEC.version, "ETHUSDT"),
        ),
    )
    cycle_id = boundary.cycle_id
    boundary_dict = boundary.to_canonical_dict()

    pending_all = [
        {"lane": "ELIGIBLE", "strategy_id": B2_STRATEGY_SPEC.strategy_id, "strategy_version": "1", "symbol": "BTCUSDT"},
        {"lane": "ELIGIBLE", "strategy_id": B2_STRATEGY_SPEC.strategy_id, "strategy_version": "1", "symbol": "ETHUSDT"},
    ]
    step_btc = {
        "lane": "ELIGIBLE",
        "strategy_id": B2_STRATEGY_SPEC.strategy_id,
        "strategy_version": "1",
        "spec_sha256": B2_STRATEGY_SPEC.spec_sha256,
        "code_sha256": B2_STRATEGY_SPEC.code_sha256,
        "symbol": "BTCUSDT",
        "status": "NO_SETUP",
        "card_id": "a" * 64,
        "episode_id": None,
        "episode_state": None,
        "journal_path": "/tmp/fake/decision.sqlite",
        "is_legacy_b2": True,
        "occupied_symbol_for_cycle": False,
        "reason": "NO_SETUP",
    }

    # Non-terminal event MUST suppress publication.
    with pytest.raises(JournalV2Error, match="CYCLE_RECEIPT_NON_TERMINAL_MUST_SUPPRESS_PUBLICATION"):
        store.append_event(
            boundary_dict=boundary_dict,
            status="CYCLE_PARTIAL_HALTED",
            completed_steps=[step_btc],
            pending_steps=[pending_all[1]],
            committed_card_ids=["a" * 64],
            production_card_ids=["a" * 64],
            publication_suppressed=False,
            logical_publication_id="f" * 64,
            halt_classification="APPROVAL_REVOKED",
            halt_error_code="APPROVAL_REVOKED_OR_INVALID",
        )

    ev_start = store.append_event(
        boundary_dict=boundary_dict,
        status="CYCLE_STARTED",
        completed_steps=[],
        pending_steps=pending_all,
        committed_card_ids=[],
        production_card_ids=[],
        publication_suppressed=True,
        logical_publication_id=None,
    )
    assert ev_start["schema"] == CYCLE_RECEIPT_V2_SCHEMA
    assert ev_start["recovery_identity"]["schema"] == RECOVERY_IDENTITY_SCHEMA
    assert ev_start["recovery_identity_id"] == ev_start["recovery_identity"]["recovery_identity_id"]
    assert ev_start["dedup_scope"] == DEDUP_SCOPE_IN_PROCESS
    assert ev_start["external_delivery_wired"] is False
    assert ev_start["cross_database_atomicity_claimed"] is False

    # Crash injection via before_commit rolls back cleanly without corrupting chain.
    with pytest.raises(JournalV2Error, match="CYCLE_RECEIPT_PERSISTENCE_FAILED"):
        store.append_event(
            boundary_dict=boundary_dict,
            status="STEP_COMMITTED",
            completed_steps=[step_btc],
            pending_steps=[pending_all[1]],
            committed_card_ids=["a" * 64],
            production_card_ids=[],
            publication_suppressed=True,
            logical_publication_id=None,
            before_commit=lambda: (_ for _ in ()).throw(RuntimeError("INJECTED_CRASH")),
        )
    reader = CycleReceiptReaderV2(store_path)
    assert len(reader.events()) == 1
    assert reader.latest_unresolved_cycle()["status"] == "CYCLE_STARTED"

    # Partial halt recorded with exact RecoveryIdentity binding committed BTCUSDT set.
    ev_partial = store.append_event(
        boundary_dict=boundary_dict,
        status="CYCLE_PARTIAL_HALTED",
        completed_steps=[step_btc],
        pending_steps=[pending_all[1]],
        committed_card_ids=["a" * 64],
        production_card_ids=[],
        publication_suppressed=True,
        logical_publication_id=None,
        halt_classification="APPROVAL_REVOKED",
        halt_error_code="APPROVAL_REVOKED_OR_INVALID",
    )
    assert ev_partial["recovery_identity"]["committed_symbol_set"] == ["BTCUSDT"]
    assert ev_partial["recovery_identity"]["pending_symbol_set"] == ["ETHUSDT"]
    assert reader.latest_unresolved_cycle()["status"] == "CYCLE_PARTIAL_HALTED"

    # CYCLE_PUBLICATION_BLOCKED enforces publication_suppressed=True and logical_publication_id=None.
    ev_blocked = store.append_event(
        boundary_dict=boundary_dict,
        status="CYCLE_PUBLICATION_BLOCKED",
        completed_steps=[step_btc, {**step_btc, "symbol": "ETHUSDT", "card_id": "b" * 64}],
        pending_steps=[],
        committed_card_ids=["a" * 64, "b" * 64],
        production_card_ids=[],
        publication_suppressed=True,
        logical_publication_id=None,
        halt_classification="APPROVAL_REVOKED",
        halt_error_code="APPROVAL_REVOKED_OR_INVALID",
        final_publication_approval={"schema": FINAL_PUBLICATION_GUARD_SCHEMA, "approved": False},
    )
    assert ev_blocked["status"] == "CYCLE_PUBLICATION_BLOCKED"
    assert reader.latest_unresolved_cycle()["status"] == "CYCLE_PUBLICATION_BLOCKED"

    step_eth = {**step_btc, "symbol": "ETHUSDT", "card_id": "b" * 64}
    pub_id = compute_cycle_logical_publication_id(cycle_id, ["a" * 64, "b" * 64, "a" * 64])
    # Terminal completion WITHOUT final_publication_approval.approved=True MUST fail closed!
    with pytest.raises(JournalV2Error, match="CYCLE_RECEIPT_FINAL_APPROVAL_REQUIRED"):
        store.append_event(
            boundary_dict=boundary_dict,
            status="CYCLE_RECOVERED_COMPLETED",
            completed_steps=[step_btc, step_eth],
            pending_steps=[],
            committed_card_ids=["a" * 64, "b" * 64],
            production_card_ids=["a" * 64, "b" * 64],
            publication_suppressed=False,
            logical_publication_id=pub_id,
            final_publication_approval={"schema": FINAL_PUBLICATION_GUARD_SCHEMA, "approved": False},
        )

    approved_attestation = {
        "schema": FINAL_PUBLICATION_GUARD_SCHEMA,
        "approved": True,
        "classification": "UNCHANGED",
        "cycle_id": cycle_id,
    }
    ev_done_1 = store.append_event(
        boundary_dict=boundary_dict,
        status="CYCLE_RECOVERED_COMPLETED",
        completed_steps=[step_btc, step_eth],
        pending_steps=[],
        committed_card_ids=["a" * 64, "b" * 64, "a" * 64],
        production_card_ids=["a" * 64, "b" * 64, "a" * 64],
        publication_suppressed=False,
        logical_publication_id=pub_id,
        final_publication_approval=approved_attestation,
    )
    assert ev_done_1["production_card_ids_deduped"] == ["a" * 64, "b" * 64]
    ev_done_2 = store.append_event(
        boundary_dict=boundary_dict,
        status="CYCLE_RECOVERED_COMPLETED",
        completed_steps=[step_btc, step_eth],
        pending_steps=[],
        committed_card_ids=["a" * 64, "b" * 64],
        production_card_ids=["a" * 64, "b" * 64],
        publication_suppressed=False,
        logical_publication_id=pub_id,
        final_publication_approval=approved_attestation,
    )
    assert ev_done_2["receipt_id"] == ev_done_1["receipt_id"]
    assert len(reader.events()) == 4
    assert reader.latest_unresolved_cycle() is None

    # Append-only triggers reject UPDATE/DELETE.
    with sqlite3.connect(store_path) as raw:
        with pytest.raises(sqlite3.DatabaseError, match="S9_CYCLE_RECEIPT_APPEND_ONLY"):
            raw.execute("DELETE FROM cycle_receipt_events")
        with pytest.raises(sqlite3.DatabaseError, match="S9_CYCLE_RECEIPT_APPEND_ONLY"):
            raw.execute("UPDATE cycle_receipt_events SET status='CYCLE_STARTED'")

    # Tampering triggers integrity failure in CycleReceiptReaderV2.
    with sqlite3.connect(store_path) as raw:
        raw.execute("DROP TRIGGER lock_cr_v2_cycle_receipt_events_UPDATE")
        raw.execute("UPDATE cycle_receipt_events SET halt_error_code='TAMPERED' WHERE seq=2")
    with pytest.raises(JournalV2Error, match="CYCLE_RECEIPT_WRONG_SCHEMA"):
        CycleReceiptReaderV2(store_path).refresh()
