"""S9-A01/A02/A05/A06/A07/A08: Catalog, selection/approval, switch/drain/rollback, shared inputs, and shadow isolation."""

from __future__ import annotations

import ast
import errno
import hashlib
import json
import os
import sqlite3
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from quant_research.strategy_lab.strategy_catalog import (
    DEFAULT_STRATEGY_CATALOG,
    SYNTHETIC_NOOP_ID,
    SYNTHETIC_NOOP_SPEC,
    CatalogEntry,
    compute_synthetic_code_sha256,
)
from quant_research.strategy_lab.strategy_journal_v2 import (
    DEDUP_SCOPE_IN_PROCESS,
    CycleReceiptReaderV2,
    CycleReceiptStoreV2,
    JournalV2Error,
    StrategyJournalV2Reader,
    compute_v2_episode_id,
    cycle_receipt_store_path,
    replay_journal_v2,
    strategy_journal_path,
)
from quant_research.strategy_lab.strategy_runtime import (
    LEGACY_RECOVERY_BASELINE_SCHEMA,
    CausalAdapterInputProvider,
    FixtureInputProvider,
    RollingCacheInputProvider,
    RuntimeExecutionError,
    SharedGenerationSnapshotAdapter,
    SharedMarketGeneration,
    StrategyRuntime,
    SymbolMarketSnapshot,
    build_shared_generation,
    derive_closed_weekly_bars,
    slice_for_strategy,
)
from quant_research.strategy_lab.strategy_selection import (
    APPROVAL_SCHEMA,
    RECOVERY_IDENTITY_SCHEMA,
    SelectionError,
    SelectionManager,
    atomic_publish_json,
    build_cycle_boundary_identity,
    build_recovery_identity,
    build_selection_document,
    cycle_boundary_from_dict,
    load_selection_file,
    parse_selection_dict,
    recovery_identity_from_dict,
    validate_selection_and_approval,
)

from quant_agent_bridge.facade import AgentFacade
from quant_core.admission import CausalAdapter
from quant_core.cli import offline_scope
from quant_core.collector import ORIGIN_FIXTURE, collect
from quant_core.engine_v1 import Engine
from quant_core.fixtures import VENUE_START_MS, FixtureClock, FixtureTransport
from quant_core.journal import Journal
from quant_core.market_context import FundingPoint, OiPoint
from quant_core.model import DEFAULT_POLICY
from quant_core.reader import CoreJournalReader
from quant_core.rolling_cache import RETENTION_OPENS, RollingCache, WriteBar
from quant_core.strategy_b2_adapter import (
    B2_STRATEGY_SPEC,
    LegacyB2Adapter,
    verify_b2_byte_parity,
)
from quant_core.strategy_contracts import (
    DAY_MS,
    WEEK_EPOCH_OFFSET_MS,
    WEEK_MS,
    DataRequirements,
    StrategyContractError,
    StrategyEvaluationInput,
    StrategyEvaluationOutput,
    StrategySpec,
    canonical_sha256,
)
from quant_transport.budget import BudgetLedger

REPO_ROOT = Path(__file__).resolve().parents[3]
CORE_SRC = REPO_ROOT / "packages/quant_core/src/quant_core"
STDLIB_TOP_LEVEL = frozenset(sys.stdlib_module_names) | frozenset({"__future__"})


@dataclass(frozen=True)
class _Bar:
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


def _private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


def _contiguous_bars(
    symbol: str,
    frame: str,
    width_ms: int,
    *,
    end_close_ms: int,
    count: int,
    base_price: Decimal = Decimal(100000),
    available_lag_ms: int = 0,
) -> tuple[_Bar, ...]:
    start_open = end_close_ms - count * width_ms
    out: list[_Bar] = []
    for idx in range(count):
        o = start_open + idx * width_ms
        c = o + width_ms
        px = base_price + Decimal(idx)
        out.append(
            _Bar(
                symbol=symbol,
                frame=frame,
                open_ms=o,
                close_ms=c,
                available_ms=c + available_lag_ms,
                open=px,
                high=px + Decimal(10),
                low=px - Decimal(10),
                close=px + Decimal(2),
                volume=Decimal(50),
            )
        )
    return tuple(out)


def _make_generation_for_cycle(
    *,
    cycle_ms: int,
    symbols: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT"),
    daily_count: int = 10,
    extra_future_bars: bool = False,
    include_funding: bool = True,
    include_oi: bool = True,
    oi_certified: bool = True,
    drop_frame: str | None = None,
    gap_frame: str | None = None,
    evidence_lane: str = "SYNTHETIC_QA_ONLY",
    price_bump: Decimal = Decimal(0),
) -> SharedMarketGeneration:
    snaps: dict[str, SymbolMarketSnapshot] = {}
    frames = (("5m", 300_000, 32), ("15m", 900_000, 32), ("1h", 3_600_000, 32), ("4h", 14_400_000, 32), ("1d", DAY_MS, daily_count))
    for sym in symbols:
        bars_map: dict[str, tuple[_Bar, ...]] = {}
        for fname, width, count in frames:
            if fname == drop_frame:
                continue
            latest_close = (cycle_ms // width) * width
            seq = list(
                _contiguous_bars(
                    sym, fname, width, end_close_ms=latest_close, count=count, base_price=Decimal(100000) + price_bump
                )
            )
            if fname == gap_frame and len(seq) >= 5:
                seq.pop(-3)
            if extra_future_bars:
                # Perturb future bars after bar_cutoff_ms & cycle_ms!
                seq.append(
                    _Bar(
                        symbol=sym,
                        frame=fname,
                        open_ms=latest_close,
                        close_ms=latest_close + width,
                        available_ms=latest_close + width,
                        open=Decimal(999999),
                        high=Decimal(1000500),
                        low=Decimal(999500),
                        close=Decimal(1000100),
                        volume=Decimal(9999),
                    )
                )
            bars_map[fname] = tuple(seq)

        funding = ()
        if include_funding:
            pts = [
                FundingPoint(
                    symbol=sym,
                    event_ms=cycle_ms - 28_800_000,
                    available_ms=cycle_ms - 28_800_000,
                    receipt_ms=None,
                    rate=Decimal("0.0001"),
                )
            ]
            if extra_future_bars:
                pts.append(
                    FundingPoint(
                        symbol=sym,
                        event_ms=cycle_ms + 28_800_000,
                        available_ms=cycle_ms + 28_800_000,
                        receipt_ms=None,
                        rate=Decimal("0.0999"),
                    )
                )
            funding = tuple(pts)

        oi = ()
        if include_oi:
            pts_oi = [
                OiPoint(
                    symbol=sym,
                    event_ms=cycle_ms - 300_000,
                    available_ms=cycle_ms - 300_000,
                    receipt_ms=None,
                    quantity=Decimal("12345.67"),
                    notional=Decimal(1234567000),
                    unit="BASE" if oi_certified else "UNKNOWN",
                    base_asset=sym.removesuffix("USDT"),
                    base_per_contract=None,
                    unit_evidence_sha=("a" * 64) if oi_certified else None,
                    unit_available_ms=(cycle_ms - 600_000) if oi_certified else None,
                )
            ]
            if extra_future_bars:
                pts_oi.append(
                    OiPoint(
                        symbol=sym,
                        event_ms=cycle_ms + 300_000,
                        available_ms=cycle_ms + 300_000,
                        receipt_ms=None,
                        quantity=Decimal(99999999),
                        notional=Decimal(9999999999),
                        unit="BASE",
                        base_asset=sym.removesuffix("USDT"),
                        base_per_contract=None,
                        unit_evidence_sha="b" * 64,
                        unit_available_ms=cycle_ms + 300_000,
                    )
                )
            oi = tuple(pts_oi)

        snaps[sym] = SymbolMarketSnapshot(
            symbol=sym,
            bars=bars_map,
            funding=funding,
            oi=oi,
            context={"quote": {"bid": "100000"}, "mark": {"price": "100001"}, "depth": {}, "instrument": {}},
        )
    return build_shared_generation(
        cycle_ms=cycle_ms,
        bar_cutoff_ms=cycle_ms,
        evidence_lane=evidence_lane,
        source_origin="OFFLINE_FIXTURE_V2",
        source_publication_sha256=canonical_sha256({"cycle_ms": cycle_ms, "lane": evidence_lane}),
        symbol_snapshots=snaps,
        source_kind="INJECTED_SYNTHETIC_FIXTURE",
    )


class _ConfigurableSyntheticStrategy:
    """Synthetic strategy supporting configurable open/trigger/expire rules for A/B switch tests."""

    def __init__(self, spec: StrategySpec, *, open_symbols: frozenset[str], ttl_ms: int) -> None:
        self._spec = spec
        self._open_symbols = open_symbols
        self._ttl_ms = ttl_ms

    @property
    def spec(self) -> StrategySpec:
        return self._spec

    def evaluate_cycle(self, eval_input: StrategyEvaluationInput) -> StrategyEvaluationOutput:
        prior = eval_input.prior_card
        prior_state = prior["episode_state"] if prior else None
        if prior is None or prior_state in {"INVALID", "EXPIRED"}:
            if eval_input.drain_only or eval_input.symbol not in self._open_symbols:
                return StrategyEvaluationOutput(
                    market_status="NO_SETUP",
                    reasons=("DRAIN_NO_NEW_EPISODE" if eval_input.drain_only else "NO_SYNTHETIC_SETUP",),
                    diagnostics={"drain_only": eval_input.drain_only},
                )
            mode = "ELIGIBLE" if self._spec.governance_ceiling == "ELIGIBLE_ALLOWED" else "SHADOW_OBSERVATION"
            group_id = f"{self._spec.strategy_id}-{eval_input.symbol}-{eval_input.cycle_ms}"
            ep_id = compute_v2_episode_id(
                strategy_id=self._spec.strategy_id,
                strategy_version=self._spec.version,
                spec_sha256=self._spec.spec_sha256,
                code_sha256=self._spec.code_sha256,
                observation_mode=mode,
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
                "expires_at_ms": eval_input.cycle_ms + self._ttl_ms,
            }
            return StrategyEvaluationOutput(
                market_status="WATCH",
                episode_id=ep_id,
                episode_state="CANDIDATE",
                episode=ep,
                reasons=("SYNTHETIC_OPENED",),
                diagnostics={"opened_ms": eval_input.cycle_ms},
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
                diagnostics={"drained": eval_input.drain_only},
                events=(("EXPIRED", {"expires_at_ms": ep["expires_at_ms"]}),),
            )
        return StrategyEvaluationOutput(
            market_status="WATCH",
            episode_id=ep_id,
            episode_state="TRIGGERED",
            episode=ep,
            reasons=("SYNTHETIC_TRIGGERED",),
            diagnostics={"drained": eval_input.drain_only},
            events=(("TRIGGER", {"cycle_ms": eval_input.cycle_ms}),),
        )


def _write_bound_artifacts(
    root: Path,
    selection_doc: dict[str, Any],
    *,
    now_utc: datetime,
    revoked: bool = False,
    valid_from_iso: str = "2025-01-01T00:00:00Z",
    valid_until_iso: str = "2027-01-01T00:00:00Z",
    destination: str = "qa-room-s9",
    approval_id: str = "approval-s9-01",
    tamper_selection_pin: bool = False,
) -> tuple[Path, Path, Path, Path, Path]:
    sel_path = root / "strategy_selection.json"
    appr_path = root / "strategy_approval.json"
    cfg_path = root / "config.json"
    rel_path = root / "RELEASE_MANIFEST.json"
    fei_path = root / "feishu.json"

    sel_raw_sha = atomic_publish_json(sel_path, selection_doc, mode=0o600)
    cfg_sha = atomic_publish_json(cfg_path, {"transport_profile": {"mode": "DIRECT"}}, mode=0o600)
    rel_sha = atomic_publish_json(rel_path, {"schema": "QUANT_S5_UNIFIED_RELEASE_V1"}, mode=0o600)
    fei_sha = atomic_publish_json(fei_path, {"receive_id": destination}, mode=0o600)

    sel_canon_sha = canonical_sha256(selection_doc)
    appr_doc = {
        "schema": APPROVAL_SCHEMA,
        "approval_id": approval_id,
        "config_sha256": cfg_sha,
        "strategy_selection_sha256": ("f" * 64) if tamper_selection_pin else sel_raw_sha,
        "strategy_selection_canonical_sha256": sel_canon_sha,
        "release_manifest_sha256": rel_sha,
        "feishu_config_sha256": fei_sha,
        "approved_destination": destination,
        "valid_from_utc": valid_from_iso,
        "valid_until_utc": valid_until_iso,
        "revoked": revoked,
    }
    atomic_publish_json(appr_path, appr_doc, mode=0o600)
    return sel_path, appr_path, cfg_path, rel_path, fei_path


def test_s9_a01_a02_static_catalog_ast_guards_and_fail_closed_pins() -> None:
    """S9-A01/A02: Static allowlist, zero dynamic imports/research deps, B2@1 sole ELIGIBLE_ALLOWED."""
    s9_modules = (
        "strategy_contracts.py",
        "strategy_b2_adapter.py",
        "strategy_catalog.py",
        "strategy_selection.py",
        "strategy_journal_v2.py",
        "strategy_runtime.py",
    )
    forbidden_imports = {
        "importlib",
        "quant_research",
        "quant_agent_bridge",
        "socket",
        "urllib",
        "http",
        "subprocess",
        "ssl",
    }
    forbidden_calls = {"eval", "exec", "__import__", "compile"}

    for fname in s9_modules:
        directory = CORE_SRC if fname in {"strategy_contracts.py", "strategy_b2_adapter.py"} else (
            REPO_ROOT / "packages/quant_research/src/quant_research/strategy_lab"
        )
        path = directory / fname
        assert path.is_file()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        top_levels: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top_levels.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    top_levels.add(node.module.split(".")[0])
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in forbidden_calls, f"{fname} calls forbidden {node.func.id}"
        assert not (top_levels & forbidden_imports), f"{fname} imports forbidden {top_levels & forbidden_imports}"
        if fname == "strategy_contracts.py":
            assert top_levels <= STDLIB_TOP_LEVEL, f"strategy_contracts must be pure stdlib: {top_levels - STDLIB_TOP_LEVEL}"

    # Every catalog strategy except frozen B2 is shadow-only.
    manifest = DEFAULT_STRATEGY_CATALOG.manifest()
    assert manifest["dynamic_loading_allowed"] is False
    assert manifest["eligible_allowed_keys"] == [["B2_TREND_SETUP_V1", "1"]]
    assert {e["strategy_id"]: e["governance_ceiling"] for e in manifest["entries"]} == {
        "B2_TREND_SETUP_V1": "ELIGIBLE_ALLOWED",
        SYNTHETIC_NOOP_ID: "SHADOW_ONLY",
        "SWEEP_RECLAIM_SHADOW_V1": "SHADOW_ONLY",
        "SQUEEZE_OI_SHADOW_V1": "SHADOW_ONLY",
        "TREND_PULLBACK_SHADOW_V1": "SHADOW_ONLY",
        "SWING_SHORT_TREND_V1": "SHADOW_ONLY",
        "SWING_MEDIUM_TREND_V1": "SHADOW_ONLY",
    }

    # Changing ANY rule parameter creates a brand-new immutable spec_sha256 & parameters_sha256.
    req = DataRequirements(symbols=("BTCUSDT",), raw_frames=("15m",), warmup_bars={"15m": 1}, decision_cadence="15m")
    code_sha = compute_synthetic_code_sha256("PARAM_IMMUTABILITY")
    s1 = StrategySpec("SYNTHETIC_PARAM_V1", "1", {"k": 10}, req, "SHADOW_ONLY", code_sha, {"src": code_sha})
    s2 = StrategySpec("SYNTHETIC_PARAM_V1", "1", {"k": 11}, req, "SHADOW_ONLY", code_sha, {"src": code_sha})
    assert s1.parameters_sha256 != s2.parameters_sha256
    assert s1.spec_sha256 != s2.spec_sha256

    # Reject binary floats in StrategySpec parameters.
    with pytest.raises(StrategyContractError, match="BINARY_FLOAT_FORBIDDEN"):
        StrategySpec("SYNTHETIC_FLOAT_V1", "1", {"k": 1.5}, req, "SHADOW_ONLY", code_sha, {"src": code_sha})

    # Unknown ID, unknown version, bad spec hash, bad code hash, ceiling violation all fail closed.
    with pytest.raises(StrategyContractError, match="UNKNOWN_STRATEGY_ID"):
        DEFAULT_STRATEGY_CATALOG.get("UNKNOWN_STRAT_V1", "1")
    with pytest.raises(StrategyContractError, match="UNKNOWN_STRATEGY_VERSION"):
        DEFAULT_STRATEGY_CATALOG.get("B2_TREND_SETUP_V1", "99")
    with pytest.raises(StrategyContractError, match="STRATEGY_SPEC_HASH_MISMATCH"):
        DEFAULT_STRATEGY_CATALOG.resolve_pinned(
            strategy_id="B2_TREND_SETUP_V1",
            version="1",
            spec_sha256="0" * 64,
            code_sha256=B2_STRATEGY_SPEC.code_sha256,
            observation_mode="ELIGIBLE",
        )
    with pytest.raises(StrategyContractError, match="STRATEGY_CODE_HASH_MISMATCH"):
        DEFAULT_STRATEGY_CATALOG.resolve_pinned(
            strategy_id="B2_TREND_SETUP_V1",
            version="1",
            spec_sha256=B2_STRATEGY_SPEC.spec_sha256,
            code_sha256="0" * 64,
            observation_mode="ELIGIBLE",
        )
    with pytest.raises(StrategyContractError, match="STRATEGY_CEILING_VIOLATION"):
        DEFAULT_STRATEGY_CATALOG.resolve_pinned(
            strategy_id=SYNTHETIC_NOOP_ID,
            version="1",
            spec_sha256=SYNTHETIC_NOOP_SPEC.spec_sha256,
            code_sha256=SYNTHETIC_NOOP_SPEC.code_sha256,
            observation_mode="ELIGIBLE",
        )

    # Real (non-synthetic) research candidate registration is rejected in S9 P1.
    with pytest.raises(StrategyContractError, match="UNAPPROVED_NON_SYNTHETIC_STRATEGY"):
        CatalogEntry(
            spec=StrategySpec("R7_H01_CANDIDATE", "1", {"k": 1}, req, "SHADOW_ONLY", code_sha, {"src": code_sha}),
            factory=lambda: None,  # type: ignore[arg-type,return-value]
            is_legacy_b2=False,
            is_synthetic_fixture=False,
        )


def test_s9_a05_selection_strict_json_atomic_approval_no_fallback_and_cycle_reload(tmp_path: Path) -> None:
    """S9-A05: Absent defaults to B2; explicit bad config fails closed with auditable last accepted identity."""
    cfg_dir = _private_dir(tmp_path / "sel_cfg")
    now_utc = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)

    # 1. Absent selection file defaults cleanly to frozen B2@1; explicit bad file NEVER falls back.
    absent_path = cfg_dir / "absent_selection.json"
    default_sel = load_selection_file(absent_path, catalog=DEFAULT_STRATEGY_CATALOG)
    assert default_sel.is_default_fallback is True
    assert default_sel.eligible.identity.strategy_id == "B2_TREND_SETUP_V1"
    assert default_sel.eligible.identity.strategy_version == "1"
    assert default_sel.shadow == () and default_sel.drain == ()

    mgr_default = SelectionManager(catalog=DEFAULT_STRATEGY_CATALOG, selection_path=absent_path)
    snap_def = mgr_default.reload_at_cycle_boundary(cycle_ms=1_735_689_600_000)
    assert snap_def.selection.is_default_fallback is True
    assert mgr_default.last_accepted_identity is not None
    assert mgr_default.last_accepted_identity["is_default_fallback"] is True

    # Once an explicit file exists at absent_path with approval_path=None, operational mode
    # MUST fail closed with APPROVAL_REQUIRED_FOR_EXPLICIT_SELECTION (zero hidden fallback).
    absent_path.write_text('{"schema":"WRONG"}', encoding="utf-8")
    absent_path.chmod(0o600)
    with pytest.raises(SelectionError, match="APPROVAL_REQUIRED_FOR_EXPLICIT_SELECTION"):
        mgr_default.reload_at_cycle_boundary(cycle_ms=1_735_690_500_000)
    assert mgr_default.audit_log[-1].status == "REJECTED"
    assert mgr_default.audit_log[-1].error_code == "APPROVAL_REQUIRED_FOR_EXPLICIT_SELECTION"

    # Even a VALID explicit selection file without approval fails closed unless allow_unapproved_synthetic=True.
    valid_explicit_doc = build_selection_document(
        selection_id="sel-explicit-no-appr",
        generation=1,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        shadow_entries=((("SYNTHETIC_SHADOW_NOOP_V1", "1"), ("BTCUSDT",)),),
    )
    atomic_publish_json(absent_path, valid_explicit_doc, mode=0o600)
    with pytest.raises(SelectionError, match="APPROVAL_REQUIRED_FOR_EXPLICIT_SELECTION"):
        validate_selection_and_approval(
            selection_path=absent_path,
            approval_path=None,
            catalog=DEFAULT_STRATEGY_CATALOG,
        )
    with pytest.raises(SelectionError, match="APPROVAL_REQUIRED_FOR_EXPLICIT_SELECTION"):
        mgr_default.reload_at_cycle_boundary(cycle_ms=1_735_690_500_000)

    # Synthetic opt-in (allow_unapproved_synthetic=True) loads the valid explicit selection,
    # still rejects malformed JSON (zero fallback), and blocks genuine evidence in StrategyRuntime!
    mgr_synth = SelectionManager(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_path=absent_path,
        approval_path=None,
        allow_unapproved_synthetic=True,
    )
    snap_synth = mgr_synth.reload_at_cycle_boundary(cycle_ms=1_735_690_500_000)
    assert snap_synth.selection.selection_id == "sel-explicit-no-appr"
    assert snap_synth.approval is None
    assert snap_synth.selection.is_default_fallback is False

    rt_unappr_genuine = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=mgr_synth,
        input_provider=FixtureInputProvider(
            lambda ms, syms: _make_generation_for_cycle(
                cycle_ms=ms, symbols=syms, evidence_lane="PERSONAL_PUBLIC_MARKET_GENUINE"
            )
        ),
        shadow_root=_private_dir(tmp_path / "unappr_sh"),
        legacy_state_dir=_private_dir(tmp_path / "unappr_leg"),
    )
    with pytest.raises(StrategyContractError, match="UNAPPROVED_SELECTION_GENUINE_FORBIDDEN"):
        rt_unappr_genuine.run_cycle(1_735_690_500_000)

    absent_path.write_text('{"schema":"WRONG"}', encoding="utf-8")
    absent_path.chmod(0o600)
    with pytest.raises(SelectionError, match="MISSING_SELECTION_KEY"):
        mgr_synth.reload_at_cycle_boundary(cycle_ms=1_735_691_400_000)
    absent_path.unlink()

    # Duplicate strategy across eligible and drain is rejected.
    dup_strat_doc = build_selection_document(
        selection_id="sel-dup-check",
        generation=1,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT",),
    )
    dup_strat_doc["drain"] = [
        {
            **dup_strat_doc["eligible"],
            "observation_mode": "DRAIN_ONLY",
            "lane": "ELIGIBLE",
        }
    ]
    with pytest.raises(SelectionError, match="DUPLICATE_STRATEGY_IN_SELECTION"):
        parse_selection_dict(dup_strat_doc, catalog=DEFAULT_STRATEGY_CATALOG)

    # Approval referencing missing selection file fails closed.
    with pytest.raises(SelectionError, match="SELECTION_FILE_MISSING_FOR_APPROVAL"):
        validate_selection_and_approval(
            selection_path=cfg_dir / "does_not_exist.json",
            approval_path=cfg_dir / "fake_approval.json",
            now_utc=now_utc,
            catalog=DEFAULT_STRATEGY_CATALOG,
        )

    # 2. Strict JSON rejections: duplicate keys, NaN, binary float, mutable parameter overrides, ceiling violation.
    bad_dup = cfg_dir / "dup.json"
    bad_dup.write_text('{"schema":"QUANT_STRATEGY_SELECTION_V1","schema":"QUANT_STRATEGY_SELECTION_V1"}', encoding="utf-8")
    bad_dup.chmod(0o600)
    with pytest.raises(SelectionError, match="DUPLICATE_JSON_KEY"):
        load_selection_file(bad_dup, catalog=DEFAULT_STRATEGY_CATALOG)

    bad_nan = cfg_dir / "nan.json"
    bad_nan.write_text('{"schema":NaN}', encoding="utf-8")
    bad_nan.chmod(0o600)
    with pytest.raises(SelectionError, match="INVALID_JSON_CONSTANT"):
        load_selection_file(bad_nan, catalog=DEFAULT_STRATEGY_CATALOG)

    bad_float = cfg_dir / "float.json"
    bad_float.write_text('{"generation":1.5}', encoding="utf-8")
    bad_float.chmod(0o600)
    with pytest.raises(SelectionError, match="BINARY_FLOAT_FORBIDDEN"):
        load_selection_file(bad_float, catalog=DEFAULT_STRATEGY_CATALOG)

    valid_gen1 = build_selection_document(
        selection_id="sel-gen-1",
        generation=1,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        shadow_entries=((("SYNTHETIC_SHADOW_NOOP_V1", "1"), ("BTCUSDT", "ETHUSDT", "SOLUSDT")),),
    )
    mutated_params = json.loads(json.dumps(valid_gen1))
    mutated_params["eligible"]["parameters"] = {"holding_hours": 10}
    with pytest.raises(SelectionError, match="MUTABLE_PARAMETERS_FORBIDDEN"):
        parse_selection_dict(mutated_params, catalog=DEFAULT_STRATEGY_CATALOG)

    promoted_shadow = json.loads(json.dumps(valid_gen1))
    promoted_shadow["eligible"] = {
        "strategy_id": SYNTHETIC_NOOP_ID,
        "version": "1",
        "spec_sha256": SYNTHETIC_NOOP_SPEC.spec_sha256,
        "code_sha256": SYNTHETIC_NOOP_SPEC.code_sha256,
        "observation_mode": "ELIGIBLE",
        "symbols": ["BTCUSDT"],
    }
    promoted_shadow["shadow"] = []
    with pytest.raises(SelectionError, match="STRATEGY_CEILING_VIOLATION"):
        parse_selection_dict(promoted_shadow, catalog=DEFAULT_STRATEGY_CATALOG)

    # Symlink and unsafe file permissions fail closed (never fall back to B2).
    real_good = cfg_dir / "real_good.json"
    atomic_publish_json(real_good, valid_gen1, mode=0o600)
    symlink_sel = cfg_dir / "sym_sel.json"
    os.symlink(real_good, symlink_sel)
    with pytest.raises(SelectionError, match="UNSAFE_OR_UNREADABLE_FILE"):
        load_selection_file(symlink_sel, catalog=DEFAULT_STRATEGY_CATALOG)

    world_writable = cfg_dir / "ww.json"
    world_writable.write_bytes(real_good.read_bytes())
    world_writable.chmod(0o666)
    with pytest.raises(SelectionError, match="UNSAFE_FILE_PERMISSIONS"):
        load_selection_file(world_writable, catalog=DEFAULT_STRATEGY_CATALOG)

    # 3. Atomic approval binding & SelectionManager cycle-boundary reload + mid-cycle drift detection.
    sel_path, appr_path, cfg_path, rel_path, fei_path = _write_bound_artifacts(
        cfg_dir, valid_gen1, now_utc=now_utc
    )
    mgr = SelectionManager(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_path=sel_path,
        approval_path=appr_path,
        config_path=cfg_path,
        release_manifest_path=rel_path,
        feishu_config_path=fei_path,
        require_owner_only_mode=True,
    )
    snap1 = mgr.reload_at_cycle_boundary(cycle_ms=1_735_689_600_000, now_utc=now_utc)
    assert snap1.selection.generation == 1
    assert mgr.last_accepted_identity is not None
    assert mgr.last_accepted_identity["selection_id"] == "sel-gen-1"

    # Corrupt selection file on disk -> cycle 2 fails closed, never activates bad config,
    # never falls back to B2 default, and preserves auditable last_accepted_identity!
    sel_path.write_text("{corrupt json", encoding="utf-8")
    sel_path.chmod(0o600)
    with pytest.raises(SelectionError):
        mgr.reload_at_cycle_boundary(cycle_ms=1_735_690_500_000, now_utc=now_utc)
    assert mgr.last_accepted_identity["selection_id"] == "sel-gen-1"
    assert mgr.last_accepted_identity["generation"] == 1
    assert mgr.audit_log[-1].status == "REJECTED"
    assert mgr.audit_log[-1].active_selection_id == "sel-gen-1"

    # Mismatched approval hash fails closed.
    valid_gen2 = build_selection_document(
        selection_id="sel-gen-2",
        generation=2,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT"),
        shadow_entries=(),
        previous_selection_sha256=snap1.selection.canonical_sha256,
    )
    _write_bound_artifacts(cfg_dir, valid_gen2, now_utc=now_utc, tamper_selection_pin=True)
    with pytest.raises(SelectionError, match="APPROVAL_SELECTION_RAW_HASH_MISMATCH"):
        mgr.reload_at_cycle_boundary(cycle_ms=1_735_691_400_000, now_utc=now_utc)
    assert mgr.last_accepted_identity["selection_id"] == "sel-gen-1"

    # Expired or revoked approval fails closed.
    _write_bound_artifacts(cfg_dir, valid_gen2, now_utc=now_utc, revoked=True)
    with pytest.raises(SelectionError, match="APPROVAL_REVOKED_OR_INVALID"):
        mgr.reload_at_cycle_boundary(cycle_ms=1_735_691_400_000, now_utc=now_utc)
    _write_bound_artifacts(
        cfg_dir, valid_gen2, now_utc=now_utc, valid_from_iso="2024-01-01T00:00:00Z", valid_until_iso="2024-02-01T00:00:00Z"
    )
    with pytest.raises(SelectionError, match="APPROVAL_EXPIRED_OR_NOT_YET_VALID"):
        mgr.reload_at_cycle_boundary(cycle_ms=1_735_691_400_000, now_utc=now_utc)

    # Clean atomic publish of gen 2 + matching approval activates cleanly at cycle boundary.
    _write_bound_artifacts(cfg_dir, valid_gen2, now_utc=now_utc, approval_id="approval-s9-02")
    snap2 = mgr.reload_at_cycle_boundary(cycle_ms=1_735_692_300_000, now_utc=now_utc)
    assert snap2.selection.generation == 2
    assert mgr.last_accepted_identity["selection_id"] == "sel-gen-2"
    mgr.verify_snapshot_unchanged(snap2, now_utc=now_utc)

    # Mid-cycle drift detected immediately.
    atomic_publish_json(cfg_path, {"transport_profile": {"mode": "DIRECT"}, "drifted": True}, mode=0o600)
    with pytest.raises(SelectionError, match="APPROVAL_ARTIFACT_HASH_MISMATCH"):
        mgr.verify_snapshot_unchanged(snap2, now_utc=now_utc)


def test_s9_a06_ab_switch_drain_conflict_expiry_rollback_restart_and_replay(tmp_path: Path) -> None:
    """S9-A06: Full offline A->B switch, DRAIN_ONLY, EXCLUSIVE_PER_SYMBOL, expiry, rollback, restart & replay."""
    cfg_dir = _private_dir(tmp_path / "switch_cfg")
    shadow_root = _private_dir(tmp_path / "switch_shadow")
    legacy_dir = _private_dir(tmp_path / "switch_legacy")
    now_utc = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)

    req = DataRequirements(
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        raw_frames=("15m",),
        warmup_bars={"15m": 1},
        decision_cadence="15m",
    )
    code_a = compute_synthetic_code_sha256("SYNTHETIC_STRAT_A@1")
    code_b = compute_synthetic_code_sha256("SYNTHETIC_STRAT_B@1")
    spec_a = StrategySpec("SYNTHETIC_STRAT_A", "1", {"arm": "A"}, req, "ELIGIBLE_ALLOWED", code_a, {"src": code_a})
    spec_b = StrategySpec("SYNTHETIC_STRAT_B", "1", {"arm": "B"}, req, "ELIGIBLE_ALLOWED", code_b, {"src": code_b})

    entry_a = CatalogEntry(
        spec=spec_a,
        factory=lambda: _ConfigurableSyntheticStrategy(spec_a, open_symbols=frozenset({"BTCUSDT"}), ttl_ms=1_800_000),
        is_legacy_b2=False,
        is_synthetic_fixture=True,
    )
    entry_b = CatalogEntry(
        spec=spec_b,
        factory=lambda: _ConfigurableSyntheticStrategy(
            spec_b, open_symbols=frozenset({"BTCUSDT", "ETHUSDT"}), ttl_ms=1_800_000
        ),
        is_legacy_b2=False,
        is_synthetic_fixture=True,
    )
    test_catalog = DEFAULT_STRATEGY_CATALOG.with_test_entries(
        (entry_a, entry_b), allow_synthetic_eligible_for_offline_test=True
    )

    t1 = 1_735_689_600_000
    t2 = t1 + 900_000
    t3 = t2 + 900_000  # A's BTCUSDT episode expires at t1 + 1_800_000 == t3
    t4 = t3 + 900_000
    t5 = t4 + 900_000

    provider = FixtureInputProvider(lambda ms, syms: _make_generation_for_cycle(cycle_ms=ms, symbols=syms))

    # Gen 1: A eligible on BTCUSDT, ETHUSDT.
    doc_g1 = build_selection_document(
        selection_id="gen1-a-active",
        generation=1,
        eligible_entry_key=("SYNTHETIC_STRAT_A", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT"),
        catalog=test_catalog,
    )
    sel_path, appr_path, cfg_path, rel_path, fei_path = _write_bound_artifacts(
        cfg_dir, doc_g1, now_utc=now_utc, approval_id="appr-g1"
    )
    mgr = SelectionManager(
        catalog=test_catalog,
        selection_path=sel_path,
        approval_path=appr_path,
        config_path=cfg_path,
        release_manifest_path=rel_path,
        feishu_config_path=fei_path,
        require_owner_only_mode=True,
    )
    runtime = StrategyRuntime(
        catalog=test_catalog,
        selection_manager=mgr,
        input_provider=provider,
        shadow_root=shadow_root,
        legacy_state_dir=legacy_dir,
    )

    r1 = runtime.run_cycle(t1, now_utc=now_utc)
    by_sym_1 = {o.symbol: o for o in r1.eligible_outcomes}
    assert by_sym_1["BTCUSDT"].episode_state == "CANDIDATE"
    assert by_sym_1["ETHUSDT"].status == "NO_SETUP"
    ep_a_btc = by_sym_1["BTCUSDT"].episode_id
    assert ep_a_btc is not None
    # Verify legacy decision.sqlite was NEVER created or touched by synthetic eligible fixtures!
    assert not (legacy_dir / "decision.sqlite").exists()

    # Cycle-boundary switch A -> B: A moves to DRAIN_ONLY preserving exact originating version/spec/code.
    doc_g2 = build_selection_document(
        selection_id="gen2-switch-a-to-b",
        generation=2,
        eligible_entry_key=("SYNTHETIC_STRAT_B", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT"),
        drain_entries=((("SYNTHETIC_STRAT_A", "1"), "ELIGIBLE", ("BTCUSDT", "ETHUSDT")),),
        catalog=test_catalog,
        previous_selection_sha256=canonical_sha256(doc_g1),
    )
    _write_bound_artifacts(cfg_dir, doc_g2, now_utc=now_utc, approval_id="appr-g2")

    r2 = runtime.run_cycle(t2, now_utc=now_utc)
    drain_2 = {o.symbol: o for o in r2.drain_outcomes}
    elig_2 = {o.symbol: o for o in r2.eligible_outcomes}
    # A drains existing BTCUSDT episode (CANDIDATE -> TRIGGERED), opens ZERO new episode on ETHUSDT.
    assert drain_2["BTCUSDT"].status == "DRAINING_ACTIVE"
    assert drain_2["BTCUSDT"].episode_id == ep_a_btc
    assert drain_2["BTCUSDT"].episode_state == "TRIGGERED"
    assert drain_2["BTCUSDT"].spec_sha256 == spec_a.spec_sha256
    assert drain_2["ETHUSDT"].status == "DRAINED_NO_ACTIVE_EPISODE"
    # EXCLUSIVE_PER_SYMBOL: B deferred on BTCUSDT, immediately opens ETHUSDT!
    assert elig_2["BTCUSDT"].status == "DEFERRED_BY_DRAINING_EPISODE"
    assert elig_2["BTCUSDT"].card_id is None
    assert elig_2["ETHUSDT"].episode_state == "CANDIDATE"
    assert elig_2["ETHUSDT"].strategy_id == "SYNTHETIC_STRAT_B"
    assert "SIGNAL_EPISODE_ONLY" in r2.episode_position_disclaimer
    assert elig_2["ETHUSDT"].card is not None
    assert elig_2["ETHUSDT"].card["exchange_position_managed"] is False
    assert elig_2["ETHUSDT"].card["account_context_status"] == "UNAVAILABLE"

    # Duplicate tick at t2 after simulated restart -> idempotent, zero duplicate rows!
    mgr_restarted = SelectionManager(
        catalog=test_catalog,
        selection_path=sel_path,
        approval_path=appr_path,
        config_path=cfg_path,
        release_manifest_path=rel_path,
        feishu_config_path=fei_path,
        require_owner_only_mode=True,
    )
    runtime_restarted = StrategyRuntime(
        catalog=test_catalog,
        selection_manager=mgr_restarted,
        input_provider=provider,
        shadow_root=shadow_root,
        legacy_state_dir=legacy_dir,
    )
    r2_dup = runtime_restarted.run_cycle(t2, now_utc=now_utc)
    assert {o.symbol: o.card_id for o in r2_dup.eligible_outcomes} == {
        o.symbol: o.card_id for o in r2.eligible_outcomes
    }

    # Cycle 3 (t3): A's BTCUSDT episode reaches terminal EXPIRED (DRAINED_TERMINAL); B stays deferred this cycle.
    r3 = runtime_restarted.run_cycle(t3, now_utc=now_utc)
    drain_3 = {o.symbol: o for o in r3.drain_outcomes}
    elig_3 = {o.symbol: o for o in r3.eligible_outcomes}
    assert drain_3["BTCUSDT"].status == "DRAINED_TERMINAL"
    assert drain_3["BTCUSDT"].episode_state == "EXPIRED"
    assert elig_3["BTCUSDT"].status == "DEFERRED_BY_DRAINING_EPISODE"
    assert elig_3["ETHUSDT"].episode_state == "TRIGGERED"

    # Cycle 4 (t4): A is fully drained -> B now takes over BTCUSDT cleanly!
    r4 = runtime_restarted.run_cycle(t4, now_utc=now_utc)
    drain_4 = {o.symbol: o for o in r4.drain_outcomes}
    elig_4 = {o.symbol: o for o in r4.eligible_outcomes}
    assert drain_4["BTCUSDT"].status == "DRAINED_NO_ACTIVE_EPISODE"
    assert elig_4["BTCUSDT"].episode_state == "CANDIDATE"
    assert elig_4["BTCUSDT"].strategy_id == "SYNTHETIC_STRAT_B"
    assert elig_4["ETHUSDT"].episode_state == "EXPIRED"

    # Rollback to A at Cycle 5 (B moves to DRAIN_ONLY): O(1) selection restore, ZERO DB downgrade!
    doc_g3_rollback = build_selection_document(
        selection_id="gen3-rollback-to-a",
        generation=3,
        eligible_entry_key=("SYNTHETIC_STRAT_A", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT"),
        drain_entries=((("SYNTHETIC_STRAT_B", "1"), "ELIGIBLE", ("BTCUSDT", "ETHUSDT")),),
        catalog=test_catalog,
        previous_selection_sha256=canonical_sha256(doc_g2),
    )
    _write_bound_artifacts(cfg_dir, doc_g3_rollback, now_utc=now_utc, approval_id="appr-g3-rb")
    r5 = runtime_restarted.run_cycle(t5, now_utc=now_utc)
    drain_5 = {o.symbol: o for o in r5.drain_outcomes}
    elig_5 = {o.symbol: o for o in r5.eligible_outcomes}
    # B drains its BTCUSDT episode (CANDIDATE -> TRIGGERED); A deferred on BTCUSDT until B drains!
    assert drain_5["BTCUSDT"].status == "DRAINING_ACTIVE"
    assert drain_5["BTCUSDT"].strategy_id == "SYNTHETIC_STRAT_B"
    assert elig_5["BTCUSDT"].status == "DEFERRED_BY_DRAINING_EPISODE"
    assert elig_5["ETHUSDT"].strategy_id == "SYNTHETIC_STRAT_A"

    # Both journals remain intact at V2 (zero DB downgrade) and pass full deterministic replay!
    jpath_a = strategy_journal_path(shadow_root, spec_a.identity("ELIGIBLE"), lane="ELIGIBLE")
    jpath_b = strategy_journal_path(shadow_root, spec_b.identity("ELIGIBLE"), lane="ELIGIBLE")
    assert len(StrategyJournalV2Reader(jpath_a).cards(symbol="BTCUSDT")) == 3  # t1, t2, t3
    assert len(StrategyJournalV2Reader(jpath_b).cards(symbol="BTCUSDT")) == 2  # t4, t5

    def _replay_input(spec_obj: StrategySpec):
        def _fn(card: dict[str, Any], prior_card: dict[str, Any] | None) -> StrategyEvaluationInput:
            gen = _make_generation_for_cycle(cycle_ms=card["evaluated_ms"], symbols=("BTCUSDT", "ETHUSDT"))
            ev, err = slice_for_strategy(
                gen,
                spec_obj,
                card["symbol"],
                prior_card=prior_card,
                drain_only=(card["observation_mode"] == "DRAIN_ONLY"),
            )
            assert ev is not None and err is None
            return ev
        return _fn

    rep_a = replay_journal_v2(jpath_a, input_provider=_replay_input(spec_a), catalog=test_catalog, symbol="BTCUSDT")
    rep_b = replay_journal_v2(jpath_b, input_provider=_replay_input(spec_b), catalog=test_catalog, symbol="BTCUSDT")
    assert rep_a["status"] == "REPLAY_MATCH" and rep_a["replayed_cards"] == 3
    assert rep_b["status"] == "REPLAY_MATCH" and rep_b["replayed_cards"] == 2

    # Synthetic eligible fixture is hard-blocked on genuine evidence lane!
    genuine_provider = FixtureInputProvider(
        lambda ms, syms: _make_generation_for_cycle(
            cycle_ms=ms, symbols=syms, evidence_lane="PERSONAL_PUBLIC_MARKET_GENUINE"
        )
    )
    rt_genuine = StrategyRuntime(
        catalog=test_catalog,
        selection_manager=mgr_restarted,
        input_provider=genuine_provider,
        shadow_root=shadow_root,
        legacy_state_dir=legacy_dir,
    )
    with pytest.raises(StrategyContractError, match="SYNTHETIC_ELIGIBLE_GENUINE_FORBIDDEN"):
        rt_genuine.run_cycle(t5 + 900_000, now_utc=now_utc)


def test_s9_a07_shared_input_single_acquisition_clocks_weekly_oi_funding_gaps_and_causality(
    tmp_path: Path,
) -> None:
    """S9-A07: Shared immutable generation acquired once, independent clocks, weekly/OI/funding/gap fail-closed, causality."""
    # 1. Complete closed-week synthetic fixture (Monday 2025-07-07T00:00:00Z = exact ISO week boundary).
    # Find an exact ISO-UTC week boundary in 2025.
    base_week_open = WEEK_EPOCH_OFFSET_MS + 2890 * WEEK_MS  # exact Monday 00:00:00Z
    cycle_week_close = base_week_open + 28 * WEEK_MS  # 28 complete weeks = 196 daily bars

    gen_full = _make_generation_for_cycle(cycle_ms=cycle_week_close, symbols=("BTCUSDT",), daily_count=196)
    weekly_spec = StrategySpec(
        strategy_id="SYNTHETIC_WEEKLY_OI_FUND_V1",
        version="1",
        parameters={"weeks": 26},
        data_requirements=DataRequirements(
            symbols=("BTCUSDT",),
            raw_frames=("15m", "1h", "1d"),
            derived_frames=("1w",),
            warmup_bars={"15m": 10, "1h": 10, "1d": 182, "1w": 26},
            decision_cadence="1w",
            requires_funding=True,
            min_funding_points=1,
            requires_oi=True,
            requires_oi_unit_cert=True,
            min_oi_points=1,
            requires_fast_context=True,
        ),
        governance_ceiling="SHADOW_ONLY",
        code_sha256=compute_synthetic_code_sha256("WEEKLY_OI_FUND"),
        dependency_digests={"src": compute_synthetic_code_sha256("WEEKLY_OI_FUND")},
    )

    # On-clock weekly boundary with 196 complete daily bars -> 26 contiguous closed 1w bars derived cleanly!
    ev_ok, err_ok = slice_for_strategy(gen_full, weekly_spec, "BTCUSDT")
    assert err_ok is None and ev_ok is not None
    assert len(ev_ok.bars["1w"]) == 26
    assert ev_ok.bars["1w"][-1].close_ms == cycle_week_close

    # Causal perturbation proof: mutating future bars, funding, and OI produces IDENTICAL generation_id & slice!
    gen_perturbed = _make_generation_for_cycle(
        cycle_ms=cycle_week_close, symbols=("BTCUSDT",), daily_count=196, extra_future_bars=True
    )
    assert gen_perturbed.generation_id == gen_full.generation_id
    ev_pert, err_pert = slice_for_strategy(gen_perturbed, weekly_spec, "BTCUSDT")
    assert err_pert is None and ev_pert == ev_ok

    # Off-clock (Monday + 15m) -> SKIPPED_OFF_SCHEDULE!
    gen_off_clock = _make_generation_for_cycle(
        cycle_ms=cycle_week_close + 900_000, symbols=("BTCUSDT",), daily_count=196
    )
    ev_off, err_off = slice_for_strategy(gen_off_clock, weekly_spec, "BTCUSDT")
    assert ev_off is None and err_off == "SKIPPED_OFF_SCHEDULE"

    # Independent clocks: 15m strategy runs on :15 while 1h strategy skips at :15 and runs at :00.
    req_1h = DataRequirements(symbols=("BTCUSDT",), raw_frames=("1h",), warmup_bars={"1h": 1}, decision_cadence="1h")
    spec_1h = StrategySpec(
        "SYNTHETIC_HOURLY_V1",
        "1",
        {"c": "1h"},
        req_1h,
        "SHADOW_ONLY",
        compute_synthetic_code_sha256("1H"),
        {"src": compute_synthetic_code_sha256("1H")},
    )
    assert slice_for_strategy(gen_off_clock, SYNTHETIC_NOOP_SPEC, "BTCUSDT")[1] is None
    assert slice_for_strategy(gen_off_clock, spec_1h, "BTCUSDT")[1] == "SKIPPED_OFF_SCHEDULE"
    assert slice_for_strategy(gen_full, spec_1h, "BTCUSDT")[1] is None

    # Fail-closed checks: missing weekly (insufficient 1d bars or missing 1 day inside week), missing frame, gap, funding, OI, OI cert.
    gen_short_1d = _make_generation_for_cycle(cycle_ms=cycle_week_close, symbols=("BTCUSDT",), daily_count=45)
    assert slice_for_strategy(gen_short_1d, weekly_spec, "BTCUSDT")[1] == "WARMUP_INSUFFICIENT"

    # Drop one single day inside the latest week -> never fabricate partial/fictitious week!
    full_days = list(gen_full.symbols["BTCUSDT"].bars["1d"])
    full_days.pop(-2)  # break the final week (only 6 days!)
    with pytest.raises(StrategyContractError, match="WEEKLY_INCOMPLETE_OR_INSUFFICIENT"):
        derive_closed_weekly_bars(
            full_days, symbol="BTCUSDT", bar_cutoff_ms=cycle_week_close, cycle_ms=cycle_week_close, required_weeks=26
        )

    assert (
        slice_for_strategy(
            _make_generation_for_cycle(cycle_ms=cycle_week_close, symbols=("BTCUSDT",), daily_count=196, drop_frame="1h"),
            weekly_spec,
            "BTCUSDT",
        )[1]
        == "MISSING_FRAME:1h"
    )
    assert (
        slice_for_strategy(
            _make_generation_for_cycle(cycle_ms=cycle_week_close, symbols=("BTCUSDT",), daily_count=196, gap_frame="15m"),
            weekly_spec,
            "BTCUSDT",
        )[1]
        == "FRAME_DATA_GAP"
    )
    assert (
        slice_for_strategy(
            _make_generation_for_cycle(
                cycle_ms=cycle_week_close, symbols=("BTCUSDT",), daily_count=196, include_funding=False
            ),
            weekly_spec,
            "BTCUSDT",
        )[1]
        == "FUNDING_MISSING_OR_INSUFFICIENT"
    )
    assert (
        slice_for_strategy(
            _make_generation_for_cycle(
                cycle_ms=cycle_week_close, symbols=("BTCUSDT",), daily_count=196, include_oi=False
            ),
            weekly_spec,
            "BTCUSDT",
        )[1]
        == "OI_MISSING_OR_INSUFFICIENT"
    )
    assert (
        slice_for_strategy(
            _make_generation_for_cycle(
                cycle_ms=cycle_week_close, symbols=("BTCUSDT",), daily_count=196, oi_certified=False
            ),
            weekly_spec,
            "BTCUSDT",
        )[1]
        == "OI_UNIT_CERT_MISSING"
    )

    # 2. Read-only RollingCache consumption: ZERO mutation of RollingCache, RETENTION_OPENS unchanged,
    #    15m strategy succeeds while 26w strategy fails closed (45d retention cannot support 26w without retention change).
    cache_root = _private_dir(tmp_path / "rc_root")
    cache = RollingCache(cache_root, "RESEARCH_OFFLINE", create=True)
    src_sha = "1" * 64
    write_bars: list[WriteBar] = []
    for fname, width, count in (("5m", 300_000, 10), ("15m", 900_000, 10), ("1h", 3_600_000, 10), ("4h", 14_400_000, 10), ("1d", DAY_MS, 45)):
        for b in _contiguous_bars("BTCUSDT", fname, width, end_close_ms=cycle_week_close, count=count):
            write_bars.append(
                WriteBar(
                    symbol=b.symbol,
                    frame=b.frame,
                    open_ms=b.open_ms,
                    close_ms=b.close_ms,
                    available_ms=b.available_ms,
                    open=b.open,
                    high=b.high,
                    low=b.low,
                    close=b.close,
                    volume=b.volume,
                    quote_volume=None,
                    trade_count=None,
                    taker_buy_volume=None,
                    taker_buy_quote_volume=None,
                    basis="SYNTHETIC",
                    receipt_ms=None,
                    source_sha=src_sha,
                    row_sha=canonical_sha256({"f": fname, "o": b.open_ms}),
                )
            )
    cache.ingest(tuple(write_bars))
    cache_db_before = hashlib.sha256(cache.path.read_bytes()).hexdigest()
    assert dict(RETENTION_OPENS) == {"5m": 4032, "15m": 96, "1h": 168, "4h": 90, "1d": 64}

    rc_provider = RollingCacheInputProvider(
        cache_root=cache_root,
        namespace="RESEARCH_OFFLINE",
        evidence_lane="SYNTHETIC_QA_ONLY",
        source_origin="OFFLINE_FIXTURE_V2",
        source_publication_sha256="2" * 64,
    )
    gen_rc = rc_provider.acquire(cycle_ms=cycle_week_close, symbols=("BTCUSDT",))
    assert rc_provider.acquisition_count == 1
    assert gen_rc.network_savings_claimed is False
    assert gen_rc.rolling_cache_retention_unchanged is True
    assert hashlib.sha256(cache.path.read_bytes()).hexdigest() == cache_db_before
    # Short-warmup 15m shadow strategy succeeds on RollingCache snapshot; 26w strategy fails closed!
    assert slice_for_strategy(gen_rc, SYNTHETIC_NOOP_SPEC, "BTCUSDT")[1] is None
    assert slice_for_strategy(gen_rc, weekly_spec, "BTCUSDT")[1] == "WARMUP_INSUFFICIENT"

    # 3. End-to-end StrategyRuntime with independent clocks (15m + 1w) and variable symbol subset (1..N).
    class _WeeklyShadow:
        def __init__(self, spec: StrategySpec) -> None:
            self._spec = spec

        @property
        def spec(self) -> StrategySpec:
            return self._spec

        def evaluate_cycle(self, eval_input: StrategyEvaluationInput) -> StrategyEvaluationOutput:
            return StrategyEvaluationOutput(
                market_status="NO_SETUP",
                reasons=("WEEKLY_COMPLETE_26W",),
                diagnostics={"weeks_count": len(eval_input.bars["1w"]), "latest_1w_close": eval_input.bars["1w"][-1].close_ms},
            )

    elig_code = compute_synthetic_code_sha256("WEEKLY_RT_ELIG")
    elig_spec = StrategySpec(
        "SYNTHETIC_WEEKLY_ELIG_V1",
        "1",
        {"arm": "weekly-test"},
        DataRequirements(
            symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
            raw_frames=("15m",),
            warmup_bars={"15m": 1},
            decision_cadence="15m",
        ),
        "ELIGIBLE_ALLOWED",
        elig_code,
        {"src": elig_code},
    )
    rt_catalog = DEFAULT_STRATEGY_CATALOG.with_test_entries(
        (
            CatalogEntry(
                elig_spec,
                lambda: _ConfigurableSyntheticStrategy(elig_spec, open_symbols=frozenset(), ttl_ms=1_800_000),
                is_synthetic_fixture=True,
            ),
            CatalogEntry(weekly_spec, lambda: _WeeklyShadow(weekly_spec), is_synthetic_fixture=True),
        ),
        allow_synthetic_eligible_for_offline_test=True,
    )
    rt_cfg_dir = _private_dir(tmp_path / "rt_weekly_cfg")
    rt_shadow_dir = _private_dir(tmp_path / "rt_weekly_shadow")
    rt_legacy_dir = _private_dir(tmp_path / "rt_weekly_legacy")
    now_utc = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)

    rt_doc = build_selection_document(
        selection_id="sel-weekly-clock-test",
        generation=1,
        eligible_entry_key=("SYNTHETIC_WEEKLY_ELIG_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        shadow_entries=(
            (("SYNTHETIC_SHADOW_NOOP_V1", "1"), ("BTCUSDT",)),
            (("SYNTHETIC_WEEKLY_OI_FUND_V1", "1"), ("BTCUSDT",)),
        ),
        catalog=rt_catalog,
    )
    sel_p, appr_p, cfg_p, rel_p, fei_p = _write_bound_artifacts(rt_cfg_dir, rt_doc, now_utc=now_utc)
    rt_mgr = SelectionManager(
        catalog=rt_catalog,
        selection_path=sel_p,
        approval_path=appr_p,
        config_path=cfg_p,
        release_manifest_path=rel_p,
        feishu_config_path=fei_p,
        require_owner_only_mode=True,
    )
    rt_provider = FixtureInputProvider(
        lambda ms, syms: _make_generation_for_cycle(cycle_ms=ms, symbols=syms, daily_count=196)
    )
    rt = StrategyRuntime(
        catalog=rt_catalog,
        selection_manager=rt_mgr,
        input_provider=rt_provider,
        shadow_root=rt_shadow_dir,
        legacy_state_dir=rt_legacy_dir,
    )
    # Run variable symbol subset (1 symbol only!) on exact ISO week close -> both 15m and 1w shadows evaluate!
    res_week = rt.run_cycle(cycle_week_close, now_utc=now_utc, symbols=("BTCUSDT",))
    assert res_week.acquisition_calls == 1 and rt_provider.acquisition_count == 1
    assert len(res_week.eligible_outcomes) == 1 and res_week.eligible_outcomes[0].symbol == "BTCUSDT"
    sh_map = {s.strategy_id: s for s in res_week.shadow_outcomes}
    assert sh_map[SYNTHETIC_NOOP_ID].status == "NO_SETUP"
    assert sh_map["SYNTHETIC_WEEKLY_OI_FUND_V1"].status == "NO_SETUP"
    assert sh_map["SYNTHETIC_WEEKLY_OI_FUND_V1"].reason == "WEEKLY_COMPLETE_26W"

    # Run +15m off-week tick -> 15m shadow evaluates, 1w shadow emits SKIPPED_OFF_SCHEDULE!
    res_off = rt.run_cycle(cycle_week_close + 900_000, now_utc=now_utc, symbols=("BTCUSDT",))
    sh_off = {s.strategy_id: s for s in res_off.shadow_outcomes}
    assert sh_off[SYNTHETIC_NOOP_ID].status == "NO_SETUP"
    assert sh_off["SYNTHETIC_WEEKLY_OI_FUND_V1"].status == "SKIPPED_OFF_SCHEDULE"


def test_s9_a08_shadow_fault_isolation_and_zero_production_mutation(tmp_path: Path) -> None:
    """S9-A08: Shadow exceptions never block B2; synthetic shadow never enters decision.sqlite or production_card_ids."""
    b2_only_dir = _private_dir(tmp_path / "b2_only")
    combined_dir = _private_dir(tmp_path / "combined_legacy")
    shadow_root = _private_dir(tmp_path / "combined_shadow")
    cfg_dir = _private_dir(tmp_path / "combined_cfg")
    now_utc = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)

    # Collect one real offline fixture publication into market_evidence.sqlite.
    clock = FixtureClock(VENUE_START_MS)
    ev_path = combined_dir / "market_evidence.sqlite"
    ledger = BudgetLedger(ev_path, clock=clock, boot="s9-shadow-iso")
    pub = collect(ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock), origin=ORIGIN_FIXTURE)

    # Control run: direct frozen B2 Engine only.
    ctrl_journal = Journal(b2_only_dir / "decision.sqlite", create=True, policy=DEFAULT_POLICY)
    ctrl_engine = Engine(CausalAdapter(ev_path, lineage_origin=ORIGIN_FIXTURE), ctrl_journal)
    ctrl_cards = {sym: ctrl_engine.evaluate(sym, scan=pub["scan"]) for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT")}

    # Register two crashing shadow strategies alongside SYNTHETIC_SHADOW_NOOP_V1@1.
    req = DataRequirements(
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        raw_frames=("15m",),
        warmup_bars={"15m": 1},
        decision_cadence="EVERY_CYCLE",
    )

    class _BoomShadow:
        def __init__(self, spec: StrategySpec, exc_cls: type[Exception]) -> None:
            self._spec = spec
            self._exc_cls = exc_cls

        @property
        def spec(self) -> StrategySpec:
            return self._spec

        def evaluate_cycle(self, eval_input: StrategyEvaluationInput) -> StrategyEvaluationOutput:
            raise self._exc_cls(f"SIMULATED_SHADOW_FAILURE:{eval_input.symbol}")

    code_boom = compute_synthetic_code_sha256("SHADOW_BOOM")
    code_zdiv = compute_synthetic_code_sha256("SHADOW_ZDIV")
    spec_boom = StrategySpec("SYNTHETIC_SHADOW_BOOM_V1", "1", {"f": "boom"}, req, "SHADOW_ONLY", code_boom, {"s": code_boom})
    spec_zdiv = StrategySpec("SYNTHETIC_SHADOW_ZDIV_V1", "1", {"f": "zdiv"}, req, "SHADOW_ONLY", code_zdiv, {"s": code_zdiv})
    catalog = DEFAULT_STRATEGY_CATALOG.with_test_entries(
        (
            CatalogEntry(spec_boom, lambda: _BoomShadow(spec_boom, RuntimeError), is_synthetic_fixture=True),
            CatalogEntry(spec_zdiv, lambda: _BoomShadow(spec_zdiv, ZeroDivisionError), is_synthetic_fixture=True),
        )
    )

    doc = build_selection_document(
        selection_id="sel-b2-plus-faulty-shadows",
        generation=1,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        shadow_entries=(
            (("SYNTHETIC_SHADOW_NOOP_V1", "1"), ("BTCUSDT", "ETHUSDT", "SOLUSDT")),
            (("SYNTHETIC_SHADOW_BOOM_V1", "1"), ("BTCUSDT", "ETHUSDT", "SOLUSDT")),
            (("SYNTHETIC_SHADOW_ZDIV_V1", "1"), ("BTCUSDT", "ETHUSDT", "SOLUSDT")),
        ),
        catalog=catalog,
    )
    sel_path, appr_path, cfg_path, rel_path, fei_path = _write_bound_artifacts(cfg_dir, doc, now_utc=now_utc)
    mgr = SelectionManager(
        catalog=catalog,
        selection_path=sel_path,
        approval_path=appr_path,
        config_path=cfg_path,
        release_manifest_path=rel_path,
        feishu_config_path=fei_path,
        require_owner_only_mode=True,
    )
    cycle_ms = ((pub["as_of_ms"] // 900_000) + 1) * 900_000
    provider = CausalAdapterInputProvider(
        evidence_db=ev_path,
        lineage_origin=ORIGIN_FIXTURE,
        scan_resolver=lambda _ms: pub["scan"],
    )
    runtime = StrategyRuntime(
        catalog=catalog,
        selection_manager=mgr,
        input_provider=provider,
        shadow_root=shadow_root,
        legacy_state_dir=combined_dir,
    )

    result = runtime.run_cycle(cycle_ms, now_utc=now_utc)

    # 1. Single shared acquisition served ALL 4 strategies (1 B2 via SharedGenerationSnapshotAdapter + 3 shadows).
    assert provider.acquisition_count == 1
    assert provider.underlying_read_count == 3
    assert result.acquisition_calls == 1
    assert result.network_savings_claimed is False

    # 2. B2 ran completely unaffected with 100% normalized byte parity vs control!
    assert len(result.eligible_outcomes) == 3
    for out in result.eligible_outcomes:
        assert out.is_legacy_b2 is True
        assert out.card is not None
        parity = verify_b2_byte_parity(ctrl_cards[out.symbol], out.card)
        assert parity["normalized_byte_parity"] is True

    # 3. production_card_ids contains ONLY B2 card IDs — ZERO shadow card IDs!
    b2_card_ids = {ctrl_cards[s]["card_id"] for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT")}
    shadow_card_ids = {s.card_id for s in result.shadow_outcomes if s.card_id is not None}
    assert set(result.production_card_ids) == b2_card_ids
    assert b2_card_ids.isdisjoint(shadow_card_ids)

    # 4. Shadow faults were isolated and recorded as bounded SHADOW_EVAL_ERROR in their own V2 journals.
    by_strat: dict[str, list[Any]] = {}
    for s_out in result.shadow_outcomes:
        by_strat.setdefault(s_out.strategy_id, []).append(s_out)
    assert all(x.status == "NO_SETUP" for x in by_strat[SYNTHETIC_NOOP_ID])
    assert all(x.status == "SHADOW_EVAL_ERROR" and x.error_type == "RuntimeError" for x in by_strat["SYNTHETIC_SHADOW_BOOM_V1"])
    assert all(x.status == "SHADOW_EVAL_ERROR" and x.error_type == "ZeroDivisionError" for x in by_strat["SYNTHETIC_SHADOW_ZDIV_V1"])

    boom_jpath = strategy_journal_path(shadow_root, spec_boom.identity("SHADOW_OBSERVATION"), lane="SHADOW")
    boom_reader = StrategyJournalV2Reader(boom_jpath)
    assert len(boom_reader.cards()) == 3
    assert all(c["market_status"] == "SHADOW_EVAL_ERROR" for c in boom_reader.cards())

    # Deterministic replay reproduces the shadow fault cleanly from the exact same shared generation!
    replay_provider = CausalAdapterInputProvider(
        evidence_db=ev_path,
        lineage_origin=ORIGIN_FIXTURE,
        scan_resolver=lambda _ms: pub["scan"],
    )
    rep_boom = replay_journal_v2(
        boom_jpath,
        input_provider=lambda card, prior: slice_for_strategy(
            replay_provider.acquire(cycle_ms=card["evaluated_ms"], symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT")),
            spec_boom,
            card["symbol"],
            prior_card=prior,
        )[0],  # type: ignore[arg-type,return-value]
        catalog=catalog,
        symbol="BTCUSDT",
    )
    assert rep_boom["status"] == "REPLAY_MATCH"

    # 5. Legacy decision.sqlite & AgentFacade contain ONLY B2 cards; bridge_outbox.sqlite never created!
    legacy_reader = CoreJournalReader(combined_dir / "decision.sqlite")
    assert {c["card_id"] for c in legacy_reader.cards()} == b2_card_ids
    facade = AgentFacade(combined_dir)
    assert {c["card_id"] for c in facade.latest_cards()} == b2_card_ids
    assert not (combined_dir / "bridge_outbox.sqlite").exists()


def test_s9_f02_shared_generation_snapshot_adapter_end_to_end_single_acquisition(tmp_path: Path) -> None:
    """S9-F02: B2 consumes SharedMarketGeneration via SharedGenerationSnapshotAdapter with acquisition_count == 1."""
    legacy_dir = _private_dir(tmp_path / "f02_legacy")
    shadow_root = _private_dir(tmp_path / "f02_shadow")
    cfg_dir = _private_dir(tmp_path / "f02_cfg")
    now_utc = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)

    clock = FixtureClock(VENUE_START_MS)
    ev_path = legacy_dir / "market_evidence.sqlite"
    pub = collect(
        BudgetLedger(ev_path, clock=clock, boot="s9-f02"),
        offline_scope("S3_PLAN_A", clock),
        FixtureTransport(clock),
        origin=ORIGIN_FIXTURE,
    )

    class _CountingAdapter:
        def __init__(self, inner: CausalAdapter) -> None:
            self._inner = inner
            self.reads: list[str] = []

        def read(self, symbol: str, *, scan: int | None = None, as_of_ms: int | None = None) -> Any:
            self.reads.append(symbol)
            return self._inner.read(symbol, scan=scan, as_of_ms=as_of_ms)

        def rejected_reference(self, *, scan: int | None, as_of_ms: int | None) -> dict[str, Any] | None:
            return None

    counting = _CountingAdapter(CausalAdapter(ev_path, lineage_origin=ORIGIN_FIXTURE))
    provider = CausalAdapterInputProvider(adapter=counting, scan_resolver=lambda _ms: pub["scan"])

    # Direct unit checks on SharedGenerationSnapshotAdapter fail-closed guards.
    cycle_ms = ((pub["as_of_ms"] // 900_000) + 1) * 900_000
    gen_no_legacy = _make_generation_for_cycle(cycle_ms=cycle_ms, symbols=("BTCUSDT",))
    with pytest.raises(Exception, match="SHARED_GENERATION_LEGACY_MARKET_MISSING"):
        SharedGenerationSnapshotAdapter(gen_no_legacy).read("BTCUSDT")

    doc = build_selection_document(
        selection_id="f02-shared-gen",
        generation=1,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        shadow_entries=((("SYNTHETIC_SHADOW_NOOP_V1", "1"), ("BTCUSDT", "ETHUSDT", "SOLUSDT")),),
    )
    sel_p, appr_p, cfg_p, rel_p, fei_p = _write_bound_artifacts(cfg_dir, doc, now_utc=now_utc)
    mgr = SelectionManager(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_path=sel_p,
        approval_path=appr_p,
        config_path=cfg_p,
        release_manifest_path=rel_p,
        feishu_config_path=fei_p,
        require_owner_only_mode=True,
    )
    runtime = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=mgr,
        input_provider=provider,
        shadow_root=shadow_root,
        legacy_state_dir=legacy_dir,
    )
    res = runtime.run_cycle(cycle_ms, now_utc=now_utc)

    # Exactly ONE acquisition and ONE underlying read per symbol for BOTH B2 and shadow!
    assert provider.acquisition_count == 1
    assert res.acquisition_calls == 1
    assert provider.underlying_read_count == 3
    assert sorted(counting.reads) == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    assert len(res.production_card_ids) == 3
    assert len(res.shadow_outcomes) == 3
    assert all(s.status == "NO_SETUP" for s in res.shadow_outcomes)


def test_s9_f03_pre_commit_snapshot_drift_guard_zero_partial_commit(tmp_path: Path) -> None:
    """S9-F03: Mid-cycle drift before drain/eligible commit aborts cleanly with ZERO partial commits."""
    now_utc = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)

    # Scenario A: Drift happens during acquire() (before drain/eligible commits begin) on B2 + legacy decision.sqlite.
    cfg_dir_a = _private_dir(tmp_path / "f03_cfg_a")
    leg_dir_a = _private_dir(tmp_path / "f03_leg_a")
    sh_dir_a = _private_dir(tmp_path / "f03_sh_a")

    clock = FixtureClock(VENUE_START_MS)
    ev_path = leg_dir_a / "market_evidence.sqlite"
    pub = collect(
        BudgetLedger(ev_path, clock=clock, boot="s9-f03-a"),
        offline_scope("S3_PLAN_A", clock),
        FixtureTransport(clock),
        origin=ORIGIN_FIXTURE,
    )
    doc_a = build_selection_document(
        selection_id="f03-drift-a",
        generation=1,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        shadow_entries=((("SYNTHETIC_SHADOW_NOOP_V1", "1"), ("BTCUSDT",)),),
    )
    sel_a, appr_a, cfg_a, rel_a, fei_a = _write_bound_artifacts(cfg_dir_a, doc_a, now_utc=now_utc)
    mgr_a = SelectionManager(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_path=sel_a,
        approval_path=appr_a,
        config_path=cfg_a,
        release_manifest_path=rel_a,
        feishu_config_path=fei_a,
        require_owner_only_mode=True,
    )
    inner_prov = CausalAdapterInputProvider(
        evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
    )

    class _DriftingAcquireProvider:
        def __init__(self) -> None:
            self.acquisition_count = 0

        def acquire(self, *, cycle_ms: int, symbols: tuple[str, ...]) -> SharedMarketGeneration:
            self.acquisition_count += 1
            gen = inner_prov.acquire(cycle_ms=cycle_ms, symbols=symbols)
            # Mutate bound config.json mid-cycle right before drain/eligible execution!
            atomic_publish_json(cfg_a, {"transport_profile": {"mode": "DIRECT"}, "drifted": True}, mode=0o600)
            return gen

    rt_a = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=mgr_a,
        input_provider=_DriftingAcquireProvider(),
        shadow_root=sh_dir_a,
        legacy_state_dir=leg_dir_a,
    )
    cycle_ms = ((pub["as_of_ms"] // 900_000) + 1) * 900_000
    with pytest.raises(SelectionError, match="APPROVAL_ARTIFACT_HASH_MISMATCH"):
        rt_a.run_cycle(cycle_ms, now_utc=now_utc)
    # Zero partial commit in legacy decision.sqlite AND zero strategy shadow/eligible journals written;
    # durable V2 cycle receipt records CYCLE_ABORTED_PRE_COMMIT with publication suppressed.
    assert not (leg_dir_a / "decision.sqlite").exists()
    assert not list((sh_dir_a / "shadow").glob("*.sqlite")) if (sh_dir_a / "shadow").exists() else True
    assert not list((sh_dir_a / "journals").glob("*.sqlite")) if (sh_dir_a / "journals").exists() else True
    rec_a = CycleReceiptReaderV2(cycle_receipt_store_path(sh_dir_a)).latest_for_cycle_ms(cycle_ms)
    assert rec_a is not None
    assert rec_a["status"] == "CYCLE_ABORTED_PRE_COMMIT"
    assert rec_a["completed_steps"] == []
    assert rec_a["publication_suppressed"] is True
    assert rec_a["logical_publication_id"] is None

    # Scenario B: Drift happens right before SQLite COMMIT inside a drain + eligible cycle (A draining, B eligible).
    cfg_dir_b = _private_dir(tmp_path / "f03_cfg_b")
    sh_dir_b = _private_dir(tmp_path / "f03_sh_b")
    leg_dir_b = _private_dir(tmp_path / "f03_leg_b")
    req = DataRequirements(("BTCUSDT", "ETHUSDT"), ("15m",), {"15m": 1}, "15m")
    ca = compute_synthetic_code_sha256("F03_A@1")
    cb = compute_synthetic_code_sha256("F03_B@1")
    sa = StrategySpec("SYNTHETIC_F03_A", "1", {"a": 1}, req, "ELIGIBLE_ALLOWED", ca, {"s": ca})
    sb = StrategySpec("SYNTHETIC_F03_B", "1", {"b": 1}, req, "ELIGIBLE_ALLOWED", cb, {"s": cb})
    ea = CatalogEntry(sa, lambda: _ConfigurableSyntheticStrategy(sa, open_symbols=frozenset({"BTCUSDT"}), ttl_ms=1_800_000), is_synthetic_fixture=True)
    eb = CatalogEntry(sb, lambda: _ConfigurableSyntheticStrategy(sb, open_symbols=frozenset({"ETHUSDT"}), ttl_ms=1_800_000), is_synthetic_fixture=True)
    cat_b = DEFAULT_STRATEGY_CATALOG.with_test_entries((ea, eb), allow_synthetic_eligible_for_offline_test=True)

    t1 = 1_735_689_600_000
    t2 = t1 + 900_000
    prov_b = FixtureInputProvider(lambda ms, syms: _make_generation_for_cycle(cycle_ms=ms, symbols=syms))
    doc_b1 = build_selection_document(
        selection_id="f03-b-gen1", generation=1, eligible_entry_key=("SYNTHETIC_F03_A", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT"), catalog=cat_b,
    )
    sel_b, appr_b, cfg_b, rel_b, fei_b = _write_bound_artifacts(cfg_dir_b, doc_b1, now_utc=now_utc, approval_id="f03-b1")
    mgr_b = SelectionManager(
        catalog=cat_b, selection_path=sel_b, approval_path=appr_b,
        config_path=cfg_b, release_manifest_path=rel_b, feishu_config_path=fei_b,
        require_owner_only_mode=True,
    )
    rt_b = StrategyRuntime(catalog=cat_b, selection_manager=mgr_b, input_provider=prov_b, shadow_root=sh_dir_b, legacy_state_dir=leg_dir_b)
    rt_b.run_cycle(t1, now_utc=now_utc)

    # Switch to gen2 (A draining BTCUSDT, B eligible) and inject drift right before A's drain commit!
    doc_b2 = build_selection_document(
        selection_id="f03-b-gen2", generation=2, eligible_entry_key=("SYNTHETIC_F03_B", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT"), drain_entries=((("SYNTHETIC_F03_A", "1"), "ELIGIBLE", ("BTCUSDT", "ETHUSDT")),),
        catalog=cat_b, previous_selection_sha256=canonical_sha256(doc_b1),
    )
    _write_bound_artifacts(cfg_dir_b, doc_b2, now_utc=now_utc, approval_id="f03-b2")

    def _drift_before_commit() -> None:
        atomic_publish_json(cfg_b, {"transport_profile": {"mode": "DIRECT"}, "drifted_in_tx": True}, mode=0o600)

    with pytest.raises(SelectionError, match="APPROVAL_ARTIFACT_HASH_MISMATCH"):
        rt_b.run_cycle(
            t2,
            now_utc=now_utc,
            before_commit_hooks={("SYNTHETIC_F03_A", "1", "BTCUSDT"): _drift_before_commit},
        )

    # Verify ZERO partial commit at t2 in A's drain journal AND ZERO cards in B's eligible journal!
    ja_path = strategy_journal_path(sh_dir_b, sa.identity("ELIGIBLE"), lane="ELIGIBLE")
    jb_path = strategy_journal_path(sh_dir_b, sb.identity("ELIGIBLE"), lane="ELIGIBLE")
    assert [c["evaluated_ms"] for c in StrategyJournalV2Reader(ja_path).cards(symbol="BTCUSDT")] == [t1]
    assert not jb_path.exists()


def test_e2_a01_immutable_cycle_boundary_identity_and_drift_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """E2-A01: Immutable CycleBoundaryIdentity and 7-way mid-cycle classification without mutating active selection."""
    cfg_dir = _private_dir(tmp_path / "e2_a01_cfg")
    now_utc = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    cycle_ms = 1_735_689_600_000

    doc_g1 = build_selection_document(
        selection_id="e2-a01-gen1",
        generation=1,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        shadow_entries=((("SYNTHETIC_SHADOW_NOOP_V1", "1"), ("BTCUSDT",)),),
    )
    sel_p, appr_p, cfg_p, rel_p, fei_p = _write_bound_artifacts(
        cfg_dir, doc_g1, now_utc=now_utc, approval_id="e2-a01-appr1"
    )
    mgr = SelectionManager(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_path=sel_p,
        approval_path=appr_p,
        config_path=cfg_p,
        release_manifest_path=rel_p,
        feishu_config_path=fei_p,
        require_owner_only_mode=True,
    )
    snap1 = mgr.reload_at_cycle_boundary(cycle_ms=cycle_ms, now_utc=now_utc)
    gen = _make_generation_for_cycle(cycle_ms=cycle_ms, symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"))
    boundary = build_cycle_boundary_identity(
        snap1,
        cycle_ms=gen.cycle_ms,
        bar_cutoff_ms=gen.bar_cutoff_ms,
        generation_id=gen.generation_id,
        source_publication_sha256=gen.source_publication_sha256,
        evidence_lane=gen.evidence_lane,
        source_origin=gen.source_origin,
        planned_steps=(
            ("ELIGIBLE", "B2_TREND_SETUP_V1", "1", "BTCUSDT"),
            ("ELIGIBLE", "B2_TREND_SETUP_V1", "1", "ETHUSDT"),
            ("ELIGIBLE", "B2_TREND_SETUP_V1", "1", "SOLUSDT"),
        ),
    )
    # Round-trip cryptographic verification & tamper rejection.
    rebuilt = cycle_boundary_from_dict(boundary.to_canonical_dict())
    assert rebuilt == boundary
    tampered = boundary.to_canonical_dict()
    tampered["selection_generation"] = 99
    with pytest.raises(SelectionError, match="CYCLE_BOUNDARY_DIGEST_MISMATCH"):
        cycle_boundary_from_dict(tampered)

    # 1. UNCHANGED.
    v_unch = mgr.inspect_mid_cycle_state(snap1, now_utc=now_utc)
    assert v_unch.classification == "UNCHANGED"
    assert v_unch.proceed is True and v_unch.halt_required is False

    # 2. NEXT_GENERATION_PENDING: valid chained gen2 with valid approval defers cleanly, never mutates active_snapshot.
    doc_g2 = build_selection_document(
        selection_id="e2-a01-gen2",
        generation=2,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        shadow_entries=((("SYNTHETIC_SHADOW_NOOP_V1", "1"), ("BTCUSDT", "ETHUSDT")),),
        previous_selection_sha256=canonical_sha256(doc_g1),
    )
    _write_bound_artifacts(cfg_dir, doc_g2, now_utc=now_utc, approval_id="e2-a01-appr2")
    v_next = mgr.inspect_mid_cycle_state(snap1, now_utc=now_utc)
    assert v_next.classification == "NEXT_GENERATION_PENDING"
    assert v_next.proceed is True and v_next.halt_required is False
    assert v_next.detected_generation == 2
    assert mgr.active_snapshot is snap1
    assert mgr.active_snapshot.selection.generation == 1

    # 3. UNAUTHORIZED_STORAGE_DRIFT: unchained gen2 (missing previous_selection_sha256 link).
    doc_g2_unchained = build_selection_document(
        selection_id="e2-a01-gen2-unchained",
        generation=2,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        previous_selection_sha256=None,
    )
    _write_bound_artifacts(cfg_dir, doc_g2_unchained, now_utc=now_utc, approval_id="e2-a01-appr2u")
    v_drift = mgr.inspect_mid_cycle_state(snap1, now_utc=now_utc)
    assert v_drift.classification == "UNAUTHORIZED_STORAGE_DRIFT"
    assert v_drift.proceed is False and v_drift.halt_required is True

    # 4. APPROVAL_REVOKED: explicit revoked=True AND missing approval file.
    _write_bound_artifacts(cfg_dir, doc_g1, now_utc=now_utc, approval_id="e2-a01-revoked", revoked=True)
    v_rev = mgr.inspect_mid_cycle_state(snap1, now_utc=now_utc)
    assert v_rev.classification == "APPROVAL_REVOKED"
    assert v_rev.halt_required is True
    appr_p.unlink()
    v_missing_appr = mgr.inspect_mid_cycle_state(snap1, now_utc=now_utc)
    assert v_missing_appr.classification == "APPROVAL_REVOKED"
    assert v_missing_appr.error_code == "APPROVAL_FILE_MISSING_MID_CYCLE"

    # 5. APPROVAL_EXPIRED (beyond valid_until_utc = 2027-01-01T00:00:00Z).
    _write_bound_artifacts(cfg_dir, doc_g1, now_utc=now_utc, approval_id="e2-a01-appr1")
    v_exp = mgr.inspect_mid_cycle_state(snap1, now_utc=now_utc + timedelta(days=60))
    assert v_exp.classification == "APPROVAL_EXPIRED"
    assert v_exp.halt_required is True

    # 6. STORAGE_CORRUPTION: malformed JSON and bad file permissions.
    sel_p.write_text("{corrupt json", encoding="utf-8")
    sel_p.chmod(0o600)
    v_corrupt = mgr.inspect_mid_cycle_state(snap1, now_utc=now_utc)
    assert v_corrupt.classification == "STORAGE_CORRUPTION"
    assert v_corrupt.halt_required is True

    # 7. TRANSIENT_FAILURE: simulated EIO during on-disk read fails closed without fallback to B2.
    _write_bound_artifacts(cfg_dir, doc_g1, now_utc=now_utc, approval_id="e2-a01-appr1-ok")

    def _raise_eio(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError(errno.EIO, "simulated transient storage I/O error")

    monkeypatch.setattr("quant_research.strategy_lab.strategy_selection.read_safe_regular_bytes", _raise_eio)
    v_trans = mgr.inspect_mid_cycle_state(snap1, now_utc=now_utc)
    assert v_trans.classification == "TRANSIENT_FAILURE"
    assert v_trans.error_code == "TRANSIENT_STORAGE_IO_ERROR"
    assert v_trans.halt_required is True
    assert mgr.active_snapshot is snap1


def test_e2_a02_later_symbol_drift_second_and_third_symbol_and_valid_next_cycle_switch(
    tmp_path: Path,
) -> None:
    """E2-A02: Valid mid-cycle next-gen switch defers cleanly; unsafe 2nd & 3rd symbol drift marks CYCLE_PARTIAL_HALTED."""
    now_utc = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)

    def _make_b2_fixture(tag: str) -> tuple[Path, dict[str, Any], dict[str, Any], int, int]:
        d = _private_dir(tmp_path / f"b2_ev_{tag}")
        clock = FixtureClock(VENUE_START_MS)
        ev_path = d / "market_evidence.sqlite"
        ledger = BudgetLedger(ev_path, clock=clock, boot=f"e2-{tag}")
        pub1 = collect(ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock), origin=ORIGIN_FIXTURE)
        clock.advance(900_000)
        pub2 = collect(ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock), origin=ORIGIN_FIXTURE)
        c1 = ((pub1["as_of_ms"] // 900_000) + 1) * 900_000
        c2 = ((pub2["as_of_ms"] // 900_000) + 1) * 900_000
        return ev_path, pub1, pub2, c1, c2

    # --- Part A: Legitimate chained next-generation switch published AFTER BTCUSDT commits, BEFORE ETHUSDT commits ---
    ev_a, pub1_a, pub2_a, c1_a, c2_a = _make_b2_fixture("valid_switch")
    cfg_a = _private_dir(tmp_path / "sw_mid_cfg")
    leg_a = _private_dir(tmp_path / "sw_mid_leg")
    sh_a = _private_dir(tmp_path / "sw_mid_sh")
    doc_g1 = build_selection_document(
        selection_id="e2-mid-gen1",
        generation=1,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        shadow_entries=((("SYNTHETIC_SHADOW_NOOP_V1", "1"), ("BTCUSDT",)),),
    )
    doc_g2 = build_selection_document(
        selection_id="e2-mid-gen2",
        generation=2,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        shadow_entries=((("SYNTHETIC_SHADOW_NOOP_V1", "1"), ("BTCUSDT", "ETHUSDT", "SOLUSDT")),),
        previous_selection_sha256=canonical_sha256(doc_g1),
    )
    sel_a, appr_a, cfile_a, rel_a, fei_a = _write_bound_artifacts(cfg_a, doc_g1, now_utc=now_utc, approval_id="sw-appr-1")
    mgr_a = SelectionManager(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_path=sel_a,
        approval_path=appr_a,
        config_path=cfile_a,
        release_manifest_path=rel_a,
        feishu_config_path=fei_a,
        require_owner_only_mode=True,
    )
    scan_map_a = {c1_a: pub1_a["scan"], c2_a: pub2_a["scan"]}
    prov_a = CausalAdapterInputProvider(
        evidence_db=ev_a, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda ms: scan_map_a[ms]
    )
    rt_a = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=mgr_a,
        input_provider=prov_a,
        shadow_root=sh_a,
        legacy_state_dir=leg_a,
    )

    def _publish_valid_gen2_before_eth() -> None:
        _write_bound_artifacts(cfg_a, doc_g2, now_utc=now_utc, approval_id="sw-appr-2")

    res_c1 = rt_a.run_cycle(
        c1_a,
        now_utc=now_utc,
        before_commit_hooks={("B2_TREND_SETUP_V1", "1", "ETHUSDT"): _publish_valid_gen2_before_eth},
    )
    # Cycle 1 completes cleanly under immutable gen1 without tearing mid-cycle!
    assert res_c1.cycle_status == "CYCLE_COMPLETED"
    assert res_c1.publication_suppressed is False
    assert res_c1.logical_publication_id is not None
    assert res_c1.selection_identity["generation"] == 1
    assert res_c1.deferred_next_generation is not None
    assert res_c1.deferred_next_generation["generation"] == 2
    assert len(res_c1.production_card_ids) == 3
    assert len(res_c1.shadow_outcomes) == 1  # gen1 shadow had BTCUSDT only!
    assert prov_a.acquisition_count == 1
    assert prov_a.underlying_read_count == 3
    assert res_c1.dedup_scope == DEDUP_SCOPE_IN_PROCESS
    assert res_c1.external_delivery_wired is False
    assert res_c1.cross_database_atomicity_claimed is False

    # Next cycle c2 cleanly adopts gen2 at cycle boundary!
    res_c2 = rt_a.run_cycle(c2_a, now_utc=now_utc)
    assert res_c2.cycle_status == "CYCLE_COMPLETED"
    assert res_c2.selection_identity["generation"] == 2
    assert len(res_c2.shadow_outcomes) == 3  # gen2 expanded shadow to 3 symbols

    # --- Part B: Unsafe APPROVAL_REVOKED on SECOND symbol (ETHUSDT, after BTCUSDT committed) ---
    ev_b, pub1_b, _pub2_b, c1_b, c2_b = _make_b2_fixture("second_sym_revoked")
    cfg_b = _private_dir(tmp_path / "sec_cfg")
    leg_b = _private_dir(tmp_path / "sec_leg")
    sh_b = _private_dir(tmp_path / "sec_sh")
    sel_b, appr_b, cfile_b, rel_b, fei_b = _write_bound_artifacts(cfg_b, doc_g1, now_utc=now_utc, approval_id="sec-appr-1")
    mgr_b = SelectionManager(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_path=sel_b,
        approval_path=appr_b,
        config_path=cfile_b,
        release_manifest_path=rel_b,
        feishu_config_path=fei_b,
        require_owner_only_mode=True,
    )
    prov_b = CausalAdapterInputProvider(
        evidence_db=ev_b, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub1_b["scan"]
    )
    rt_b = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=mgr_b,
        input_provider=prov_b,
        shadow_root=sh_b,
        legacy_state_dir=leg_b,
    )

    def _revoke_before_eth() -> None:
        _write_bound_artifacts(cfg_b, doc_g1, now_utc=now_utc, approval_id="sec-appr-rev", revoked=True)

    res_b = rt_b.run_cycle(
        c1_b,
        now_utc=now_utc,
        before_commit_hooks={("B2_TREND_SETUP_V1", "1", "ETHUSDT"): _revoke_before_eth},
    )
    assert res_b.cycle_status == "CYCLE_PARTIAL_HALTED"
    assert res_b.publication_suppressed is True
    assert res_b.logical_publication_id is None
    assert res_b.production_card_ids == ()
    assert len(res_b.committed_card_ids) == 1
    assert [s["symbol"] for s in res_b.completed_steps] == ["BTCUSDT"]
    assert [s["symbol"] for s in res_b.pending_steps] == ["ETHUSDT", "SOLUSDT"]
    assert res_b.halt_classification == "APPROVAL_REVOKED"
    assert res_b.halt_error_code == "APPROVAL_REVOKED_OR_INVALID"
    assert res_b.shadow_outcomes == ()
    # Preserved BTCUSDT row intact in frozen decision.sqlite (NO destructive rollback!).
    legacy_cards_b = CoreJournalReader(leg_b / "decision.sqlite").cards()
    assert [c["symbol"] for c in legacy_cards_b] == ["BTCUSDT"]
    assert legacy_cards_b[0]["card_id"] == res_b.committed_card_ids[0]
    # Advancing to next cycle c2_b is blocked until reconciliation!
    with pytest.raises(RuntimeExecutionError, match="UNRESOLVED_PARTIAL_CYCLE_REQUIRES_RECONCILIATION"):
        rt_b.run_cycle(c2_b, now_utc=now_utc)
    # Reconciling while approval is STILL revoked -> explicit safe halt (CYCLE_RECOVERY_HALTED).
    rec_rev = rt_b.reconcile_cycle(res_b.cycle_id, now_utc=now_utc)
    assert rec_rev.cycle_status == "CYCLE_RECOVERY_HALTED"
    assert rec_rev.publication_suppressed is True
    assert rec_rev.logical_publication_id is None
    assert rec_rev.halt_classification == "APPROVAL_REVOKED"
    assert [c["symbol"] for c in CoreJournalReader(leg_b / "decision.sqlite").cards()] == ["BTCUSDT"]

    # --- Part C: Unsafe STORAGE_CORRUPTION on THIRD symbol (SOLUSDT, after BTCUSDT & ETHUSDT committed) ---
    ev_c, pub1_c, _pub2_c, c1_c, _c2_c = _make_b2_fixture("third_sym_corrupt")
    cfg_c = _private_dir(tmp_path / "thd_cfg")
    leg_c = _private_dir(tmp_path / "thd_leg")
    sh_c = _private_dir(tmp_path / "thd_sh")
    sel_c, appr_c, cfile_c, rel_c, fei_c = _write_bound_artifacts(cfg_c, doc_g1, now_utc=now_utc, approval_id="thd-appr-1")
    mgr_c = SelectionManager(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_path=sel_c,
        approval_path=appr_c,
        config_path=cfile_c,
        release_manifest_path=rel_c,
        feishu_config_path=fei_c,
        require_owner_only_mode=True,
    )
    prov_c = CausalAdapterInputProvider(
        evidence_db=ev_c, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub1_c["scan"]
    )
    orig_gen_c = CausalAdapterInputProvider(
        evidence_db=ev_c, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub1_c["scan"]
    ).acquire(cycle_ms=c1_c, symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"))

    rt_c = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=mgr_c,
        input_provider=prov_c,
        shadow_root=sh_c,
        legacy_state_dir=leg_c,
    )

    def _corrupt_before_sol() -> None:
        sel_c.write_text("{corrupt_at_third_symbol", encoding="utf-8")
        sel_c.chmod(0o600)

    res_c = rt_c.run_cycle(
        c1_c,
        now_utc=now_utc,
        before_commit_hooks={("B2_TREND_SETUP_V1", "1", "SOLUSDT"): _corrupt_before_sol},
    )
    assert res_c.cycle_status == "CYCLE_PARTIAL_HALTED"
    assert res_c.publication_suppressed is True
    assert res_c.logical_publication_id is None
    assert res_c.production_card_ids == ()
    assert [s["symbol"] for s in res_c.completed_steps] == ["BTCUSDT", "ETHUSDT"]
    assert [s["symbol"] for s in res_c.pending_steps] == ["SOLUSDT"]
    assert res_c.halt_classification == "STORAGE_CORRUPTION"
    assert sorted(c["symbol"] for c in CoreJournalReader(leg_c / "decision.sqlite").cards()) == ["BTCUSDT", "ETHUSDT"]

    # Restore exact gen1 artifacts, cold-restart runtime, and deterministically recover ONLY SOLUSDT.
    _write_bound_artifacts(cfg_c, doc_g1, now_utc=now_utc, approval_id="thd-appr-1")
    rt_c_restarted = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=SelectionManager(
            catalog=DEFAULT_STRATEGY_CATALOG,
            selection_path=sel_c,
            approval_path=appr_c,
            config_path=cfile_c,
            release_manifest_path=rel_c,
            feishu_config_path=fei_c,
            require_owner_only_mode=True,
        ),
        input_provider=CausalAdapterInputProvider(
            evidence_db=ev_c, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub1_c["scan"]
        ),
        shadow_root=sh_c,
        legacy_state_dir=leg_c,
    )
    rec_c = rt_c_restarted.reconcile_cycle(original_generation=orig_gen_c, now_utc=now_utc)
    assert rec_c.cycle_status == "CYCLE_RECOVERED_COMPLETED"
    assert rec_c.reconciled_from_restart is True
    assert rec_c.publication_suppressed is False
    assert rec_c.logical_publication_id is not None
    assert len(rec_c.production_card_ids) == 3
    assert len(set(rec_c.production_card_ids)) == 3
    assert sorted(c["symbol"] for c in CoreJournalReader(leg_c / "decision.sqlite").cards()) == [
        "BTCUSDT",
        "ETHUSDT",
        "SOLUSDT",
    ]
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        rep = LegacyB2Adapter.replay_legacy_with_adapter(
            CausalAdapter(ev_c, lineage_origin=ORIGIN_FIXTURE), leg_c / "decision.sqlite", symbol=sym
        )
        assert rep["status"] == "REPLAY_MATCH"


def test_e2_a02_restart_reconciliation_crash_before_and_after_commit_idempotency_and_drain(
    tmp_path: Path,
) -> None:
    """E2-A02: Crash between legacy commit and V2 receipt, repeated recovery idempotency, and drain invariants."""
    now_utc = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    clock = FixtureClock(VENUE_START_MS)
    ev_dir = _private_dir(tmp_path / "recon_ev")
    ev_path = ev_dir / "market_evidence.sqlite"
    pub = collect(
        BudgetLedger(ev_path, clock=clock, boot="e2-recon"),
        offline_scope("S3_PLAN_A", clock),
        FixtureTransport(clock),
        origin=ORIGIN_FIXTURE,
    )
    cycle_ms = ((pub["as_of_ms"] // 900_000) + 1) * 900_000
    doc = build_selection_document(
        selection_id="e2-recon-gen1",
        generation=1,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        shadow_entries=((("SYNTHETIC_SHADOW_NOOP_V1", "1"), ("BTCUSDT", "ETHUSDT", "SOLUSDT")),),
    )

    # Control clean uninterrupted run for exact logical_publication_id and production_card_ids comparison.
    ctrl_cfg = _private_dir(tmp_path / "ctrl_cfg")
    ctrl_leg = _private_dir(tmp_path / "ctrl_leg")
    ctrl_sh = _private_dir(tmp_path / "ctrl_sh")
    c_sel, c_appr, c_cfg, c_rel, c_fei = _write_bound_artifacts(ctrl_cfg, doc, now_utc=now_utc, approval_id="recon-appr-1")
    ctrl_rt = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=SelectionManager(
            catalog=DEFAULT_STRATEGY_CATALOG,
            selection_path=c_sel,
            approval_path=c_appr,
            config_path=c_cfg,
            release_manifest_path=c_rel,
            feishu_config_path=c_fei,
            require_owner_only_mode=True,
        ),
        input_provider=CausalAdapterInputProvider(
            evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
        ),
        shadow_root=ctrl_sh,
        legacy_state_dir=ctrl_leg,
    )
    ctrl_res = ctrl_rt.run_cycle(cycle_ms, now_utc=now_utc)
    assert ctrl_res.cycle_status == "CYCLE_COMPLETED"

    # --- Part A: Crash immediately AFTER BTCUSDT legacy commit and BEFORE V2 STEP_COMMITTED receipt ---
    a_cfg = _private_dir(tmp_path / "crash_after_btc_cfg")
    a_leg = _private_dir(tmp_path / "crash_after_btc_leg")
    a_sh = _private_dir(tmp_path / "crash_after_btc_sh")
    a_sel, a_appr, a_cfile, a_rel, a_fei = _write_bound_artifacts(a_cfg, doc, now_utc=now_utc, approval_id="recon-appr-1")
    rt_crash = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=SelectionManager(
            catalog=DEFAULT_STRATEGY_CATALOG,
            selection_path=a_sel,
            approval_path=a_appr,
            config_path=a_cfile,
            release_manifest_path=a_rel,
            feishu_config_path=a_fei,
            require_owner_only_mode=True,
        ),
        input_provider=CausalAdapterInputProvider(
            evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
        ),
        shadow_root=a_sh,
        legacy_state_dir=a_leg,
    )
    with pytest.raises(JournalV2Error, match="CYCLE_RECEIPT_PERSISTENCE_FAILED"):
        rt_crash.run_cycle(
            cycle_ms,
            now_utc=now_utc,
            receipt_before_commit_hooks={
                ("STEP_COMMITTED", "BTCUSDT"): lambda: (_ for _ in ()).throw(
                    RuntimeError("CRASH_BETWEEN_LEGACY_BTC_COMMIT_AND_V2_RECEIPT")
                )
            },
        )
    # Prove BTCUSDT IS durably on disk while V2 store only has CYCLE_STARTED!
    assert [c["symbol"] for c in CoreJournalReader(a_leg / "decision.sqlite").cards()] == ["BTCUSDT"]
    ev_before_recon = CycleReceiptReaderV2(cycle_receipt_store_path(a_sh)).events()
    assert [e["status"] for e in ev_before_recon] == ["CYCLE_STARTED"]

    # Cold restart fresh StrategyRuntime and reconcile with exact original generation!
    orig_gen = CausalAdapterInputProvider(
        evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
    ).acquire(cycle_ms=cycle_ms, symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"))
    rt_restarted = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=SelectionManager(
            catalog=DEFAULT_STRATEGY_CATALOG,
            selection_path=a_sel,
            approval_path=a_appr,
            config_path=a_cfile,
            release_manifest_path=a_rel,
            feishu_config_path=a_fei,
            require_owner_only_mode=True,
        ),
        input_provider=CausalAdapterInputProvider(
            evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
        ),
        shadow_root=a_sh,
        legacy_state_dir=a_leg,
    )
    rec1 = rt_restarted.reconcile_cycle(original_generation=orig_gen, now_utc=now_utc)
    assert rec1.cycle_status == "CYCLE_RECOVERED_COMPLETED"
    assert rec1.publication_suppressed is False
    assert rec1.production_card_ids == ctrl_res.production_card_ids
    assert rec1.logical_publication_id == ctrl_res.logical_publication_id
    assert len(CoreJournalReader(a_leg / "decision.sqlite").cards()) == 3
    receipt_count_after_rec1 = len(CycleReceiptReaderV2(cycle_receipt_store_path(a_sh)).events())

    # Repeated recovery (2nd & 3rd call) AND duplicate run_cycle(cycle_ms): 100% idempotent, zero new writes!
    rec2 = rt_restarted.reconcile_cycle(rec1.cycle_id, now_utc=now_utc)
    rec3 = rt_restarted.reconcile_cycle(rec1.cycle_id, now_utc=now_utc)
    dup_run = rt_restarted.run_cycle(cycle_ms, now_utc=now_utc)
    assert rec2.logical_publication_id == rec1.logical_publication_id == rec3.logical_publication_id == dup_run.logical_publication_id
    assert rec2.cycle_receipt_id == rec1.cycle_receipt_id == rec3.cycle_receipt_id == dup_run.cycle_receipt_id
    assert rec2.production_card_ids == rec1.production_card_ids == dup_run.production_card_ids
    assert len(CycleReceiptReaderV2(cycle_receipt_store_path(a_sh)).events()) == receipt_count_after_rec1
    assert len(CoreJournalReader(a_leg / "decision.sqlite").cards()) == 3

    # --- Part B: Crash immediately AFTER all 3 commits and BEFORE CYCLE_COMPLETED receipt ---
    b_cfg = _private_dir(tmp_path / "crash_after_all3_cfg")
    b_leg = _private_dir(tmp_path / "crash_after_all3_leg")
    b_sh = _private_dir(tmp_path / "crash_after_all3_sh")
    b_sel, b_appr, b_cfile, b_rel, b_fei = _write_bound_artifacts(b_cfg, doc, now_utc=now_utc, approval_id="recon-appr-1")
    rt_b_crash = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=SelectionManager(
            catalog=DEFAULT_STRATEGY_CATALOG,
            selection_path=b_sel,
            approval_path=b_appr,
            config_path=b_cfile,
            release_manifest_path=b_rel,
            feishu_config_path=b_fei,
            require_owner_only_mode=True,
        ),
        input_provider=CausalAdapterInputProvider(
            evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
        ),
        shadow_root=b_sh,
        legacy_state_dir=b_leg,
    )
    with pytest.raises(JournalV2Error, match="CYCLE_RECEIPT_PERSISTENCE_FAILED"):
        rt_b_crash.run_cycle(
            cycle_ms,
            now_utc=now_utc,
            receipt_before_commit_hooks={
                ("CYCLE_COMPLETED", "*"): lambda: (_ for _ in ()).throw(
                    RuntimeError("CRASH_BEFORE_CYCLE_COMPLETED")
                )
            },
        )
    assert len(CoreJournalReader(b_leg / "decision.sqlite").cards()) == 3
    rec_b = rt_b_crash.reconcile_cycle(now_utc=now_utc)
    assert rec_b.cycle_status == "CYCLE_RECOVERED_COMPLETED"
    assert rec_b.logical_publication_id == ctrl_res.logical_publication_id
    assert rec_b.production_card_ids == ctrl_res.production_card_ids
    assert len(CoreJournalReader(b_leg / "decision.sqlite").cards()) == 3

    # --- Part C: Crash mid-switch between drain commit and eligible commit preserves DRAIN_ONLY & EXCLUSIVE_PER_SYMBOL ---
    d_cfg = _private_dir(tmp_path / "drain_recon_cfg")
    d_sh = _private_dir(tmp_path / "drain_recon_sh")
    d_leg = _private_dir(tmp_path / "drain_recon_leg")
    req = DataRequirements(("BTCUSDT", "ETHUSDT"), ("15m",), {"15m": 1}, "15m")
    ca = compute_synthetic_code_sha256("E2_DRAIN_A")
    cb = compute_synthetic_code_sha256("E2_DRAIN_B")
    sa = StrategySpec("SYNTHETIC_E2_DA", "1", {"arm": "A"}, req, "ELIGIBLE_ALLOWED", ca, {"s": ca})
    sb = StrategySpec("SYNTHETIC_E2_DB", "1", {"arm": "B"}, req, "ELIGIBLE_ALLOWED", cb, {"s": cb})
    ea = CatalogEntry(sa, lambda: _ConfigurableSyntheticStrategy(sa, open_symbols=frozenset({"BTCUSDT"}), ttl_ms=1_800_000), is_synthetic_fixture=True)
    eb = CatalogEntry(sb, lambda: _ConfigurableSyntheticStrategy(sb, open_symbols=frozenset({"BTCUSDT", "ETHUSDT"}), ttl_ms=1_800_000), is_synthetic_fixture=True)
    d_cat = DEFAULT_STRATEGY_CATALOG.with_test_entries((ea, eb), allow_synthetic_eligible_for_offline_test=True)
    t1 = 1_735_689_600_000
    t2 = t1 + 900_000
    d_prov = FixtureInputProvider(lambda ms, syms: _make_generation_for_cycle(cycle_ms=ms, symbols=syms))
    d_doc1 = build_selection_document(
        selection_id="e2-dr-g1", generation=1, eligible_entry_key=("SYNTHETIC_E2_DA", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT"), catalog=d_cat,
    )
    d_sel, d_appr, d_cfile, d_rel, d_fei = _write_bound_artifacts(d_cfg, d_doc1, now_utc=now_utc, approval_id="dr-a1")
    d_mgr = SelectionManager(
        catalog=d_cat, selection_path=d_sel, approval_path=d_appr, config_path=d_cfile,
        release_manifest_path=d_rel, feishu_config_path=d_fei, require_owner_only_mode=True,
    )
    d_rt = StrategyRuntime(catalog=d_cat, selection_manager=d_mgr, input_provider=d_prov, shadow_root=d_sh, legacy_state_dir=d_leg)
    d_rt.run_cycle(t1, now_utc=now_utc)

    d_doc2 = build_selection_document(
        selection_id="e2-dr-g2", generation=2, eligible_entry_key=("SYNTHETIC_E2_DB", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT"),
        drain_entries=((("SYNTHETIC_E2_DA", "1"), "ELIGIBLE", ("BTCUSDT", "ETHUSDT")),),
        catalog=d_cat, previous_selection_sha256=canonical_sha256(d_doc1),
    )
    _write_bound_artifacts(d_cfg, d_doc2, now_utc=now_utc, approval_id="dr-a2")
    # Crash right before B commits ETHUSDT (after A drained BTCUSDT and B was deferred on BTCUSDT!).
    d_res_halt = d_rt.run_cycle(
        t2,
        now_utc=now_utc,
        before_commit_hooks={
            ("SYNTHETIC_E2_DB", "1", "ETHUSDT"): lambda: (_ for _ in ()).throw(
                RuntimeError("CRASH_BEFORE_B_ETH_COMMIT")
            )
        },
    )
    assert d_res_halt.cycle_status == "CYCLE_PARTIAL_HALTED"
    assert d_res_halt.publication_suppressed is True
    assert [s["symbol"] for s in d_res_halt.pending_steps] == ["ETHUSDT"]

    # Cold restart and recover t2 with original generation -> preserves EXCLUSIVE_PER_SYMBOL and DRAIN_ONLY!
    d_rt_re = StrategyRuntime(
        catalog=d_cat,
        selection_manager=SelectionManager(
            catalog=d_cat, selection_path=d_sel, approval_path=d_appr, config_path=d_cfile,
            release_manifest_path=d_rel, feishu_config_path=d_fei, require_owner_only_mode=True,
        ),
        input_provider=FixtureInputProvider(lambda ms, syms: _make_generation_for_cycle(cycle_ms=ms, symbols=syms)),
        shadow_root=d_sh,
        legacy_state_dir=d_leg,
    )
    d_rec = d_rt_re.reconcile_cycle(
        original_generation=_make_generation_for_cycle(cycle_ms=t2, symbols=("BTCUSDT", "ETHUSDT")),
        now_utc=now_utc,
    )
    assert d_rec.cycle_status == "CYCLE_RECOVERED_COMPLETED"
    elig_rec = {o.symbol: o for o in d_rec.eligible_outcomes}
    drain_rec = {o.symbol: o for o in d_rec.drain_outcomes}
    assert drain_rec["BTCUSDT"].status == "DRAINING_ACTIVE"
    assert drain_rec["ETHUSDT"].status == "DRAINED_NO_ACTIVE_EPISODE"
    assert elig_rec["BTCUSDT"].status == "DEFERRED_BY_DRAINING_EPISODE"
    assert elig_rec["ETHUSDT"].episode_state == "CANDIDATE"
    assert not (d_leg / "decision.sqlite").exists()

    # Deterministic replay passes on both V2 journals after recovery!
    ja_p = strategy_journal_path(d_sh, sa.identity("ELIGIBLE"), lane="ELIGIBLE")
    jb_p = strategy_journal_path(d_sh, sb.identity("ELIGIBLE"), lane="ELIGIBLE")
    assert (
        replay_journal_v2(
            ja_p,
            input_provider=lambda c, p: slice_for_strategy(
                _make_generation_for_cycle(cycle_ms=c["evaluated_ms"], symbols=("BTCUSDT", "ETHUSDT")),
                sa,
                c["symbol"],
                prior_card=p,
                drain_only=(c["observation_mode"] == "DRAIN_ONLY"),
            )[0],  # type: ignore[arg-type,return-value]
            catalog=d_cat,
            symbol="BTCUSDT",
        )["status"]
        == "REPLAY_MATCH"
    )
    assert (
        replay_journal_v2(
            jb_p,
            input_provider=lambda c, p: slice_for_strategy(
                _make_generation_for_cycle(cycle_ms=c["evaluated_ms"], symbols=("BTCUSDT", "ETHUSDT")),
                sb,
                c["symbol"],
                prior_card=p,
            )[0],  # type: ignore[arg-type,return-value]
            catalog=d_cat,
            symbol="ETHUSDT",
        )["status"]
        == "REPLAY_MATCH"
    )


def test_e2_a03_adversarial_receipt_persistence_failure_and_ambiguous_restart_safe_halt(
    tmp_path: Path,
) -> None:
    """E2-A03: Adversarial receipt persistence failure, missing/mismatched generation, ambiguous disk conflict, and catalog loss."""
    now_utc = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    clock = FixtureClock(VENUE_START_MS)
    ev_dir = _private_dir(tmp_path / "adv_ev")
    ev_path = ev_dir / "market_evidence.sqlite"
    pub = collect(
        BudgetLedger(ev_path, clock=clock, boot="e2-adv"),
        offline_scope("S3_PLAN_A", clock),
        FixtureTransport(clock),
        origin=ORIGIN_FIXTURE,
    )
    cycle_ms = ((pub["as_of_ms"] // 900_000) + 1) * 900_000
    doc = build_selection_document(
        selection_id="e2-adv-gen1",
        generation=1,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
    )

    # 1. Receipt persistence failure BEFORE first symbol commits -> fails closed with ZERO legacy commits!
    p1_cfg = _private_dir(tmp_path / "adv_p1_cfg")
    p1_leg = _private_dir(tmp_path / "adv_p1_leg")
    p1_sh = _private_dir(tmp_path / "adv_p1_sh")
    p1_sel, p1_appr, p1_cfile, p1_rel, p1_fei = _write_bound_artifacts(p1_cfg, doc, now_utc=now_utc, approval_id="adv-1")
    rt_p1 = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=SelectionManager(
            catalog=DEFAULT_STRATEGY_CATALOG,
            selection_path=p1_sel,
            approval_path=p1_appr,
            config_path=p1_cfile,
            release_manifest_path=p1_rel,
            feishu_config_path=p1_fei,
            require_owner_only_mode=True,
        ),
        input_provider=CausalAdapterInputProvider(
            evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
        ),
        shadow_root=p1_sh,
        legacy_state_dir=p1_leg,
    )
    with pytest.raises(JournalV2Error, match="CYCLE_RECEIPT_PERSISTENCE_FAILED"):
        rt_p1.run_cycle(
            cycle_ms,
            now_utc=now_utc,
            receipt_before_commit_hooks={
                ("CYCLE_STARTED", "*"): lambda: (_ for _ in ()).throw(OSError("ENOSPC_SIMULATED"))
            },
        )
    assert not (p1_leg / "decision.sqlite").exists()

    # 2. Mismatched / unavailable original generation during restart recovery -> explicit CYCLE_RECOVERY_HALTED!
    p2_cfg = _private_dir(tmp_path / "adv_p2_cfg")
    p2_leg = _private_dir(tmp_path / "adv_p2_leg")
    p2_sh = _private_dir(tmp_path / "adv_p2_sh")
    p2_sel, p2_appr, p2_cfile, p2_rel, p2_fei = _write_bound_artifacts(p2_cfg, doc, now_utc=now_utc, approval_id="adv-2")
    rt_p2 = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=SelectionManager(
            catalog=DEFAULT_STRATEGY_CATALOG,
            selection_path=p2_sel,
            approval_path=p2_appr,
            config_path=p2_cfile,
            release_manifest_path=p2_rel,
            feishu_config_path=p2_fei,
            require_owner_only_mode=True,
        ),
        input_provider=CausalAdapterInputProvider(
            evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
        ),
        shadow_root=p2_sh,
        legacy_state_dir=p2_leg,
    )
    res_p2 = rt_p2.run_cycle(
        cycle_ms,
        now_utc=now_utc,
        before_commit_hooks={
            ("B2_TREND_SETUP_V1", "1", "ETHUSDT"): lambda: (_ for _ in ()).throw(
                RuntimeError("ETH_TRANSIENT_CRASH")
            )
        },
    )
    assert res_p2.cycle_status == "CYCLE_PARTIAL_HALTED"

    # 2a. Mismatched original generation -> CYCLE_RECOVERY_HALTED (RECOVERY_GENERATION_DIGEST_MISMATCH).
    drifted_gen = _make_generation_for_cycle(cycle_ms=cycle_ms, symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"))
    halt_mismatch = rt_p2.reconcile_cycle(res_p2.cycle_id, original_generation=drifted_gen, now_utc=now_utc)
    assert halt_mismatch.cycle_status == "CYCLE_RECOVERY_HALTED"
    assert halt_mismatch.publication_suppressed is True
    assert halt_mismatch.logical_publication_id is None
    assert halt_mismatch.halt_error_code == "RECOVERY_GENERATION_DIGEST_MISMATCH"

    # 2b. Unavailable original generation (provider fails) -> CYCLE_RECOVERY_HALTED (RECOVERY_ORIGINAL_GENERATION_UNAVAILABLE).
    class _UnavailableProvider:
        def acquire(self, *, cycle_ms: int, symbols: tuple[str, ...]) -> SharedMarketGeneration:
            raise RuntimeError("ARCHIVE_GENERATION_UNAVAILABLE")

    rt_p2_unavail = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=rt_p2.selection_manager,
        input_provider=_UnavailableProvider(),
        shadow_root=p2_sh,
        legacy_state_dir=p2_leg,
    )
    halt_unavail = rt_p2_unavail.reconcile_cycle(res_p2.cycle_id, now_utc=now_utc)
    assert halt_unavail.cycle_status == "CYCLE_RECOVERY_HALTED"
    assert halt_unavail.halt_error_code == "RECOVERY_ORIGINAL_GENERATION_UNAVAILABLE"

    # 3. Receipt persistence failure while writing CYCLE_PARTIAL_HALTED after BTC committed -> fails closed!
    p3_cfg = _private_dir(tmp_path / "adv_p3_cfg")
    p3_leg = _private_dir(tmp_path / "adv_p3_leg")
    p3_sh = _private_dir(tmp_path / "adv_p3_sh")
    p3_sel, p3_appr, p3_cfile, p3_rel, p3_fei = _write_bound_artifacts(p3_cfg, doc, now_utc=now_utc, approval_id="adv-3")
    rt_p3 = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=SelectionManager(
            catalog=DEFAULT_STRATEGY_CATALOG,
            selection_path=p3_sel,
            approval_path=p3_appr,
            config_path=p3_cfile,
            release_manifest_path=p3_rel,
            feishu_config_path=p3_fei,
            require_owner_only_mode=True,
        ),
        input_provider=CausalAdapterInputProvider(
            evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
        ),
        shadow_root=p3_sh,
        legacy_state_dir=p3_leg,
    )
    with pytest.raises(JournalV2Error, match="CYCLE_RECEIPT_PERSISTENCE_FAILED"):
        rt_p3.run_cycle(
            cycle_ms,
            now_utc=now_utc,
            before_commit_hooks={
                ("B2_TREND_SETUP_V1", "1", "ETHUSDT"): lambda: (_ for _ in ()).throw(
                    RuntimeError("ETH_FAULT")
                )
            },
            receipt_before_commit_hooks={
                ("CYCLE_PARTIAL_HALTED", "*"): lambda: (_ for _ in ()).throw(
                    OSError("DISK_FULL_ON_PARTIAL_HALT_RECEIPT")
                )
            },
        )
    # BTC committed row is preserved, and cycle remains unresolved so advancing to next cycle fails closed!
    assert [c["symbol"] for c in CoreJournalReader(p3_leg / "decision.sqlite").cards()] == ["BTCUSDT"]
    with pytest.raises(RuntimeExecutionError, match="UNRESOLVED_PARTIAL_CYCLE_REQUIRES_RECONCILIATION"):
        rt_p3.run_cycle(cycle_ms + 900_000, now_utc=now_utc)

    # 4. Ambiguous disk state: corrupted legacy decision.sqlite detected on restart -> CYCLE_RECOVERY_HALTED!
    with sqlite3.connect(p3_leg / "decision.sqlite") as raw:
        raw.execute("DROP TRIGGER lock_cards_update")
        raw.execute("UPDATE cards SET payload='{}'")
    halt_corrupt = rt_p3.reconcile_cycle(now_utc=now_utc)
    assert halt_corrupt.cycle_status == "CYCLE_RECOVERY_HALTED"
    assert halt_corrupt.halt_error_code == "RECOVERY_JOURNAL_INTEGRITY_ERROR"
    assert halt_corrupt.publication_suppressed is True
    assert halt_corrupt.logical_publication_id is None

    # 5. Missing retained strategy version in catalog at recovery -> CYCLE_RECOVERY_HALTED!
    p5_cfg = _private_dir(tmp_path / "adv_p5_cfg")
    p5_sh = _private_dir(tmp_path / "adv_p5_sh")
    p5_leg = _private_dir(tmp_path / "adv_p5_leg")
    req = DataRequirements(("BTCUSDT", "ETHUSDT"), ("15m",), {"15m": 1}, "15m")
    c5 = compute_synthetic_code_sha256("ADV_P5_STRAT")
    s5 = StrategySpec("SYNTHETIC_ADV_P5", "1", {"x": 5}, req, "ELIGIBLE_ALLOWED", c5, {"s": c5})
    e5 = CatalogEntry(s5, lambda: _ConfigurableSyntheticStrategy(s5, open_symbols=frozenset(), ttl_ms=1_800_000), is_synthetic_fixture=True)
    cat5 = DEFAULT_STRATEGY_CATALOG.with_test_entries((e5,), allow_synthetic_eligible_for_offline_test=True)
    d5 = build_selection_document(
        selection_id="adv-p5-g1", generation=1, eligible_entry_key=("SYNTHETIC_ADV_P5", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT"), catalog=cat5,
    )
    p5_sel, p5_appr, p5_cfile, p5_rel, p5_fei = _write_bound_artifacts(p5_cfg, d5, now_utc=now_utc, approval_id="adv-5")
    t5 = 1_735_689_600_000
    rt_p5 = StrategyRuntime(
        catalog=cat5,
        selection_manager=SelectionManager(
            catalog=cat5, selection_path=p5_sel, approval_path=p5_appr, config_path=p5_cfile,
            release_manifest_path=p5_rel, feishu_config_path=p5_fei, require_owner_only_mode=True,
        ),
        input_provider=FixtureInputProvider(lambda ms, syms: _make_generation_for_cycle(cycle_ms=ms, symbols=syms)),
        shadow_root=p5_sh,
        legacy_state_dir=p5_leg,
    )
    res_p5 = rt_p5.run_cycle(
        t5,
        now_utc=now_utc,
        before_commit_hooks={
            ("SYNTHETIC_ADV_P5", "1", "ETHUSDT"): lambda: (_ for _ in ()).throw(RuntimeError("ETH_FAIL"))
        },
    )
    assert res_p5.cycle_status == "CYCLE_PARTIAL_HALTED"
    rt_p5_missing_cat = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,  # missing SYNTHETIC_ADV_P5!
        selection_manager=SelectionManager(
            catalog=DEFAULT_STRATEGY_CATALOG, selection_path=p5_sel, approval_path=p5_appr,
            config_path=p5_cfile, release_manifest_path=p5_rel, feishu_config_path=p5_fei,
            require_owner_only_mode=True,
        ),
        input_provider=FixtureInputProvider(lambda ms, syms: _make_generation_for_cycle(cycle_ms=ms, symbols=syms)),
        shadow_root=p5_sh,
        legacy_state_dir=p5_leg,
    )
    halt_cat = rt_p5_missing_cat.reconcile_cycle(res_p5.cycle_id, now_utc=now_utc)
    assert halt_cat.cycle_status == "CYCLE_RECOVERY_HALTED"
    assert halt_cat.halt_error_code == "RECOVERY_STRATEGY_VERSION_UNAVAILABLE"
    assert halt_cat.publication_suppressed is True


def test_f4_final_publication_approval_guard_blocks_revoked_expired_drifted_and_unapproved(
    tmp_path: Path,
) -> None:
    """F4 P2 Gate 1: Explicit fail-closed final publication approval guard prevents leaked/published outputs."""
    now_utc = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    ev_dir = _private_dir(tmp_path / "f4_pub_ev")
    clock = FixtureClock(VENUE_START_MS)
    ev_path = ev_dir / "market_evidence.sqlite"
    pub = collect(
        BudgetLedger(ev_path, clock=clock, boot="f4-pub-guard"),
        offline_scope("S3_PLAN_A", clock),
        FixtureTransport(clock),
        origin=ORIGIN_FIXTURE,
    )
    cycle_ms = ((pub["as_of_ms"] // 900_000) + 1) * 900_000
    doc = build_selection_document(
        selection_id="f4-pub-gen1",
        generation=1,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        shadow_entries=((("SYNTHETIC_SHADOW_NOOP_V1", "1"), ("BTCUSDT",)),),
    )

    # --- Case 1: Approval revoked AFTER all 3 symbols committed and right BEFORE CYCLE_COMPLETED commits ---
    c1_cfg, c1_leg, c1_sh = (
        _private_dir(tmp_path / "f4_c1_cfg"),
        _private_dir(tmp_path / "f4_c1_leg"),
        _private_dir(tmp_path / "f4_c1_sh"),
    )
    s1, a1, cf1, r1, f1 = _write_bound_artifacts(c1_cfg, doc, now_utc=now_utc, approval_id="f4-pub-a1")
    rt1 = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=SelectionManager(
            selection_path=s1,
            approval_path=a1,
            config_path=cf1,
            release_manifest_path=r1,
            feishu_config_path=f1,
            require_owner_only_mode=True,
        ),
        input_provider=CausalAdapterInputProvider(
            evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
        ),
        shadow_root=c1_sh,
        legacy_state_dir=c1_leg,
    )

    def _revoke_right_before_publish() -> None:
        _write_bound_artifacts(c1_cfg, doc, now_utc=now_utc, approval_id="f4-pub-a1-rev", revoked=True)

    res_blocked = rt1.run_cycle(
        cycle_ms,
        now_utc=now_utc,
        receipt_before_commit_hooks={("CYCLE_COMPLETED", "*"): _revoke_right_before_publish},
    )
    assert res_blocked.cycle_status == "CYCLE_PUBLICATION_BLOCKED"
    assert res_blocked.final_publication_approved is False
    assert res_blocked.publication_suppressed is True
    assert res_blocked.logical_publication_id is None
    assert res_blocked.production_card_ids == ()
    assert len(res_blocked.committed_card_ids) == 3
    assert res_blocked.halt_classification == "APPROVAL_REVOKED"
    assert res_blocked.halt_error_code == "APPROVAL_REVOKED_OR_INVALID"
    assert res_blocked.recovery_identity_id is not None
    assert sorted(res_blocked.recovery_identity["committed_symbol_set"]) == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    # Explicit visibility gate fails closed with zero leaked IDs!
    with pytest.raises(RuntimeExecutionError, match="CYCLE_NOT_PUBLISHABLE"):
        rt1.verify_cycle_publishable(res_blocked.cycle_id, now_utc=now_utc)
    # Advancing to next cycle is blocked until reconciled!
    with pytest.raises(RuntimeExecutionError, match="UNRESOLVED_PARTIAL_CYCLE_REQUIRES_RECONCILIATION"):
        rt1.run_cycle(cycle_ms + 900_000, now_utc=now_utc)
    # Reconciling while STILL revoked -> stays halted/suppressed!
    rec_still_rev = rt1.reconcile_cycle(
        res_blocked.cycle_id,
        expected_recovery_identity=res_blocked.recovery_identity,
        now_utc=now_utc,
    )
    assert rec_still_rev.cycle_status == "CYCLE_RECOVERY_HALTED"
    assert rec_still_rev.publication_suppressed is True
    assert rec_still_rev.production_card_ids == ()
    # Restore valid approval -> reconcile completes cleanly with zero duplicate legacy rows!
    _write_bound_artifacts(c1_cfg, doc, now_utc=now_utc, approval_id="f4-pub-a1")
    rec_ok = rt1.reconcile_cycle(
        res_blocked.cycle_id,
        expected_recovery_identity=res_blocked.recovery_identity,
        now_utc=now_utc,
    )
    assert rec_ok.cycle_status == "CYCLE_RECOVERED_COMPLETED"
    assert rec_ok.final_publication_approved is True
    assert rec_ok.publication_suppressed is False
    assert rec_ok.logical_publication_id is not None
    assert len(rec_ok.production_card_ids) == 3
    assert len(CoreJournalReader(c1_leg / "decision.sqlite").cards()) == 3
    pub_view = rt1.verify_cycle_publishable(rec_ok.cycle_id, now_utc=now_utc)
    assert pub_view["logical_publication_id"] == rec_ok.logical_publication_id
    assert tuple(pub_view["production_card_ids"]) == rec_ok.production_card_ids

    # --- Case 2: Approval revoked right before CYCLE_RECOVERED_COMPLETED during restart recovery ---
    c2_cfg, c2_leg, c2_sh = (
        _private_dir(tmp_path / "f4_c2_cfg"),
        _private_dir(tmp_path / "f4_c2_leg"),
        _private_dir(tmp_path / "f4_c2_sh"),
    )
    s2, a2, cf2, r2, f2 = _write_bound_artifacts(c2_cfg, doc, now_utc=now_utc, approval_id="f4-pub-a2")
    orig_gen = CausalAdapterInputProvider(
        evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
    ).acquire(cycle_ms=cycle_ms, symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"))
    rt2 = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=SelectionManager(
            selection_path=s2,
            approval_path=a2,
            config_path=cf2,
            release_manifest_path=r2,
            feishu_config_path=f2,
            require_owner_only_mode=True,
        ),
        input_provider=CausalAdapterInputProvider(
            evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
        ),
        shadow_root=c2_sh,
        legacy_state_dir=c2_leg,
    )
    res_p2 = rt2.run_cycle(
        cycle_ms,
        now_utc=now_utc,
        before_commit_hooks={
            ("B2_TREND_SETUP_V1", "1", "ETHUSDT"): lambda: (_ for _ in ()).throw(RuntimeError("ETH_CRASH"))
        },
    )
    assert res_p2.cycle_status == "CYCLE_PARTIAL_HALTED"
    res_rec_blocked = rt2.reconcile_cycle(
        res_p2.cycle_id,
        expected_recovery_identity=res_p2.recovery_identity,
        original_generation=orig_gen,
        now_utc=now_utc,
        receipt_before_commit_hooks={
            ("CYCLE_RECOVERED_COMPLETED", "*"): lambda: _write_bound_artifacts(
                c2_cfg, doc, now_utc=now_utc, approval_id="f4-pub-a2-rev", revoked=True
            )  # type: ignore[dict-item]
        },
    )
    assert res_rec_blocked.cycle_status == "CYCLE_PUBLICATION_BLOCKED"
    assert res_rec_blocked.final_publication_approved is False
    assert res_rec_blocked.publication_suppressed is True
    assert res_rec_blocked.logical_publication_id is None
    assert res_rec_blocked.production_card_ids == ()
    assert res_rec_blocked.halt_classification == "APPROVAL_REVOKED"

    # --- Case 3: Post-completion expiry or bound-file drift blocks visibility, duplicate run_cycle, and repeat reconcile ---
    with pytest.raises(SelectionError, match="APPROVAL_EXPIRED_OR_NOT_YET_VALID"):
        rt1.verify_cycle_publishable(rec_ok.cycle_id, now_utc=now_utc + timedelta(days=60))
    with pytest.raises(SelectionError, match="APPROVAL_EXPIRED_OR_NOT_YET_VALID"):
        rt1.reconcile_cycle(rec_ok.cycle_id, now_utc=now_utc + timedelta(days=60))
    atomic_publish_json(cf1, {"transport_profile": {"mode": "DIRECT"}, "drifted": True}, mode=0o600)
    with pytest.raises(SelectionError, match="APPROVAL_ARTIFACT_HASH_MISMATCH"):
        rt1.verify_cycle_publishable(rec_ok.cycle_id, now_utc=now_utc)
    with pytest.raises(SelectionError, match="APPROVAL_ARTIFACT_HASH_MISMATCH"):
        rt1.run_cycle(cycle_ms, now_utc=now_utc)

    # --- Case 4: Unapproved explicit selection denied by Final Publication Approval Guard ---
    u_cfg = _private_dir(tmp_path / "f4_unappr_cfg")
    u_sel = u_cfg / "strategy_selection.json"
    atomic_publish_json(u_sel, doc, mode=0o600)
    u_mgr = SelectionManager(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_path=u_sel,
        approval_path=None,
        require_owner_only_mode=True,
        allow_unapproved_synthetic=False,
    )
    boundary_from_ok = cycle_boundary_from_dict(rec_ok.cycle_boundary_identity)
    u_verdict = u_mgr.verify_final_publication_approval(boundary_from_ok, now_utc=now_utc)
    assert u_verdict.approved is False
    assert u_verdict.error_code == "APPROVAL_REQUIRED_FOR_EXPLICIT_SELECTION"


def test_f4_exact_recovery_identity_binding_fail_closed_mismatches_tamper_and_idempotent_resume(
    tmp_path: Path,
) -> None:
    """F4 P2 Gate 2: Exact immutable RecoveryIdentity rejects every mismatch/tamper and resumes idempotently."""
    now_utc = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    ev_dir = _private_dir(tmp_path / "f4_ri_ev")
    clock = FixtureClock(VENUE_START_MS)
    ev_path = ev_dir / "market_evidence.sqlite"
    pub = collect(
        BudgetLedger(ev_path, clock=clock, boot="f4-ri"),
        offline_scope("S3_PLAN_A", clock),
        FixtureTransport(clock),
        origin=ORIGIN_FIXTURE,
    )
    cycle_ms = ((pub["as_of_ms"] // 900_000) + 1) * 900_000
    doc = build_selection_document(
        selection_id="f4-ri-gen1",
        generation=1,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        shadow_entries=((("SYNTHETIC_SHADOW_NOOP_V1", "1"), ("BTCUSDT",)),),
    )

    cfg_d, leg_d, sh_d = (
        _private_dir(tmp_path / "f4_ri_cfg"),
        _private_dir(tmp_path / "f4_ri_leg"),
        _private_dir(tmp_path / "f4_ri_sh"),
    )
    sel_p, appr_p, cfile_p, rel_p, fei_p = _write_bound_artifacts(cfg_d, doc, now_utc=now_utc, approval_id="f4-ri-a1")
    orig_gen = CausalAdapterInputProvider(
        evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
    ).acquire(cycle_ms=cycle_ms, symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"))
    rt = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=SelectionManager(
            selection_path=sel_p,
            approval_path=appr_p,
            config_path=cfile_p,
            release_manifest_path=rel_p,
            feishu_config_path=fei_p,
            require_owner_only_mode=True,
        ),
        input_provider=CausalAdapterInputProvider(
            evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
        ),
        shadow_root=sh_d,
        legacy_state_dir=leg_d,
    )

    # Trigger CYCLE_PARTIAL_HALTED after BTCUSDT commits, before ETHUSDT/SOLUSDT.
    res_halt = rt.run_cycle(
        cycle_ms,
        now_utc=now_utc,
        before_commit_hooks={
            ("B2_TREND_SETUP_V1", "1", "ETHUSDT"): lambda: (_ for _ in ()).throw(RuntimeError("ETH_TRANSIENT"))
        },
    )
    assert res_halt.cycle_status == "CYCLE_PARTIAL_HALTED"
    ri = recovery_identity_from_dict(res_halt.recovery_identity)
    assert ri.schema == RECOVERY_IDENTITY_SCHEMA
    assert ri.cycle_id == res_halt.cycle_id
    assert ri.generation_digest == orig_gen.generation_id
    assert ri.selection_digest == res_halt.selection_identity["canonical_sha256"]
    assert ri.approval_digest == res_halt.selection_identity["approval_raw_sha256"]
    assert ri.committed_symbol_set == ("BTCUSDT",)
    assert ri.pending_symbol_set == ("ETHUSDT", "SOLUSDT")

    def _forged_ri(**overrides: Any) -> dict[str, Any]:
        body = {
            k: v
            for k, v in ri.to_canonical_dict().items()
            if k not in {"recovery_digest", "recovery_identity_id"}
        }
        body.update(overrides)
        rd = canonical_sha256(body)
        rid = canonical_sha256([RECOVERY_IDENTITY_SCHEMA, rd])
        return {**body, "recovery_digest": rd, "recovery_identity_id": rid}

    # Verify EVERY mismatch dimension fails closed with CYCLE_RECOVERY_HALTED and ZERO new legacy rows!
    mismatch_cases = [
        (_forged_ri(cycle_id="1" * 64), "RECOVERY_IDENTITY_CYCLE_MISMATCH"),
        (_forged_ri(generation_digest="2" * 64), "RECOVERY_IDENTITY_GENERATION_MISMATCH"),
        (_forged_ri(selection_digest="3" * 64), "RECOVERY_IDENTITY_SELECTION_MISMATCH"),
        (_forged_ri(approval_digest="4" * 64), "RECOVERY_IDENTITY_APPROVAL_MISMATCH"),
        (_forged_ri(committed_symbol_set_digest="5" * 64), "RECOVERY_IDENTITY_COMMITTED_SET_MISMATCH"),
        ({**ri.to_canonical_dict(), "approval_digest": "6" * 64}, "RECOVERY_IDENTITY_DIGEST_MISMATCH"),
    ]
    for bad_ri, expected_code in mismatch_cases:
        h = rt.reconcile_cycle(
            res_halt.cycle_id,
            expected_recovery_identity=bad_ri,
            original_generation=orig_gen,
            now_utc=now_utc,
        )
        assert h.cycle_status == "CYCLE_RECOVERY_HALTED"
        assert h.halt_error_code == expected_code
        assert h.publication_suppressed is True
        assert h.logical_publication_id is None
        assert h.production_card_ids == ()
        assert len(CoreJournalReader(leg_d / "decision.sqlite").cards()) == 1

    # Explicit expected_selection_digest, expected_approval_digest, and expected_recovery_identity_id mismatches!
    assert (
        rt.reconcile_cycle(
            res_halt.cycle_id,
            expected_selection_digest="a" * 64,
            original_generation=orig_gen,
            now_utc=now_utc,
        ).halt_error_code
        == "RECOVERY_IDENTITY_SELECTION_MISMATCH"
    )
    assert (
        rt.reconcile_cycle(
            res_halt.cycle_id,
            expected_approval_digest="b" * 64,
            original_generation=orig_gen,
            now_utc=now_utc,
        ).halt_error_code
        == "RECOVERY_IDENTITY_APPROVAL_MISMATCH"
    )
    assert (
        rt.reconcile_cycle(
            res_halt.cycle_id,
            expected_recovery_identity_id="c" * 64,
            original_generation=orig_gen,
            now_utc=now_utc,
        ).halt_error_code
        == "RECOVERY_IDENTITY_MISMATCH"
    )
    assert len(CoreJournalReader(leg_d / "decision.sqlite").cards()) == 1

    # Exact matching RecoveryIdentity succeeds cleanly and idempotently!
    rec1 = rt.reconcile_cycle(
        res_halt.cycle_id,
        expected_recovery_identity=res_halt.recovery_identity,
        expected_recovery_identity_id=res_halt.recovery_identity_id,
        expected_selection_digest=ri.selection_digest,
        expected_approval_digest=ri.approval_digest,
        original_generation=orig_gen,
        now_utc=now_utc,
    )
    assert rec1.cycle_status == "CYCLE_RECOVERED_COMPLETED"
    assert rec1.final_publication_approved is True
    assert rec1.publication_suppressed is False
    assert rec1.logical_publication_id is not None
    assert len(rec1.production_card_ids) == 3
    assert len(CoreJournalReader(leg_d / "decision.sqlite").cards()) == 3
    ev_count_after_rec1 = len(CycleReceiptReaderV2(cycle_receipt_store_path(sh_d)).events())

    # Repeated idempotent resume with exact same partial-halt RecoveryIdentity -> zero duplicate rows!
    rec2 = rt.reconcile_cycle(
        res_halt.cycle_id,
        expected_recovery_identity=res_halt.recovery_identity,
        expected_recovery_identity_id=res_halt.recovery_identity_id,
        now_utc=now_utc,
    )
    assert rec2.logical_publication_id == rec1.logical_publication_id
    assert rec2.cycle_receipt_id == rec1.cycle_receipt_id
    assert rec2.production_card_ids == rec1.production_card_ids
    assert len(CycleReceiptReaderV2(cycle_receipt_store_path(sh_d)).events()) == ev_count_after_rec1
    assert len(CoreJournalReader(leg_d / "decision.sqlite").cards()) == 3

    # Repeated resume with mismatched RecoveryIdentity on already-completed cycle -> fails closed!
    with pytest.raises(SelectionError, match="RECOVERY_IDENTITY_APPROVAL_MISMATCH"):
        rt.reconcile_cycle(
            res_halt.cycle_id,
            expected_recovery_identity=_forged_ri(approval_digest="9" * 64),
            now_utc=now_utc,
        )

    # Disk committed-set drift after CYCLE_PARTIAL_HALTED (external ETHUSDT commit not in partial receipt) -> fails closed!
    d2_cfg, d2_leg, d2_sh = (
        _private_dir(tmp_path / "f4_ri_d2_cfg"),
        _private_dir(tmp_path / "f4_ri_d2_leg"),
        _private_dir(tmp_path / "f4_ri_d2_sh"),
    )
    s2, a2, cf2, r2, f2 = _write_bound_artifacts(d2_cfg, doc, now_utc=now_utc, approval_id="f4-ri-a2")
    rt_d2 = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=SelectionManager(
            selection_path=s2,
            approval_path=a2,
            config_path=cf2,
            release_manifest_path=r2,
            feishu_config_path=f2,
            require_owner_only_mode=True,
        ),
        input_provider=CausalAdapterInputProvider(
            evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
        ),
        shadow_root=d2_sh,
        legacy_state_dir=d2_leg,
    )
    halt_d2 = rt_d2.run_cycle(
        cycle_ms,
        now_utc=now_utc,
        before_commit_hooks={
            ("B2_TREND_SETUP_V1", "1", "ETHUSDT"): lambda: (_ for _ in ()).throw(RuntimeError("ETH_HALT"))
        },
    )
    assert halt_d2.cycle_status == "CYCLE_PARTIAL_HALTED"
    # Externally commit ETHUSDT into decision.sqlite after partial halt receipt was written!
    Engine(
        CausalAdapter(ev_path, lineage_origin=ORIGIN_FIXTURE),
        Journal(d2_leg / "decision.sqlite", create=False, policy=DEFAULT_POLICY),
    ).evaluate("ETHUSDT", scan=pub["scan"])
    drift_halt = rt_d2.reconcile_cycle(
        halt_d2.cycle_id,
        expected_recovery_identity=halt_d2.recovery_identity,
        original_generation=orig_gen,
        now_utc=now_utc,
    )
    assert drift_halt.cycle_status == "CYCLE_RECOVERY_HALTED"
    assert drift_halt.halt_error_code == "RECOVERY_COMMITTED_SET_DRIFT_VS_RECEIPT"
    assert drift_halt.publication_suppressed is True

    # Tampered partial-cycle record inside cycle_receipts_v2.sqlite -> reader & reconcile fail closed!
    rc_path = cycle_receipt_store_path(d2_sh)
    with sqlite3.connect(rc_path) as raw:
        raw.execute("DROP TRIGGER lock_cr_v2_cycle_receipt_events_UPDATE")
        raw.execute(
            "UPDATE cycle_receipt_events SET recovery_identity_id=? WHERE status='CYCLE_PARTIAL_HALTED'",
            ("f" * 64,),
        )
    with pytest.raises(JournalV2Error, match="CYCLE_RECEIPT_WRONG_SCHEMA"):
        rt_d2.reconcile_cycle(halt_d2.cycle_id, now_utc=now_utc)

    # Direct verification of build_recovery_identity sensitivity to committed set changes.
    b_obj = cycle_boundary_from_dict(res_halt.cycle_boundary_identity)
    ri_empty = build_recovery_identity(b_obj, completed_steps=(), pending_steps=res_halt.pending_steps)
    assert ri_empty.committed_symbol_set_digest != ri.committed_symbol_set_digest
    assert ri_empty.recovery_identity_id != ri.recovery_identity_id


class _SimulatedProcessKill(BaseException):
    """Simulates abrupt process termination right after CYCLE_STARTED before any symbol executes."""


def test_p2_closeout_e2_f02_prior_same_publication_never_misattributed_and_safe_halts(
    tmp_path: Path,
) -> None:
    """P2-Closeout A01: Repeated same publication across cycles never misattributes prior card as later commit."""
    now_utc = datetime(2026, 11, 29, 2, 0, tzinfo=UTC)
    ev_dir = _private_dir(tmp_path / "p2c_a01_ev")
    clock = FixtureClock(VENUE_START_MS)
    ev_path = ev_dir / "market_evidence.sqlite"
    pub = collect(
        BudgetLedger(ev_path, clock=clock, boot="p2c-a01"),
        offline_scope("S3_PLAN_A", clock),
        FixtureTransport(clock),
        origin=ORIGIN_FIXTURE,
    )
    c1_ms = ((pub["as_of_ms"] // 900_000) + 1) * 900_000
    c2_ms = c1_ms + 900_000
    doc = build_selection_document(
        selection_id="p2c-a01-gen1",
        generation=1,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT"),
    )

    # --- Case 1: Two S9 cycles sharing the exact same publication; Cycle 1 commits BTCUSDT,
    # Cycle 2 writes CYCLE_STARTED and crashes BEFORE ANY current-cycle commit! ---
    a_cfg, a_leg, a_sh = (
        _private_dir(tmp_path / "a01_1_cfg"),
        _private_dir(tmp_path / "a01_1_leg"),
        _private_dir(tmp_path / "a01_1_sh"),
    )
    s1, a1, cf1, r1, f1 = _write_bound_artifacts(a_cfg, doc, now_utc=now_utc, approval_id="p2c-a1")
    mgr_a = SelectionManager(
        selection_path=s1,
        approval_path=a1,
        config_path=cf1,
        release_manifest_path=r1,
        feishu_config_path=f1,
        require_owner_only_mode=True,
    )
    rt_a = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=mgr_a,
        input_provider=CausalAdapterInputProvider(
            evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
        ),
        shadow_root=a_sh,
        legacy_state_dir=a_leg,
    )
    c1_res = rt_a.run_cycle(c1_ms, now_utc=now_utc, symbols=("BTCUSDT",))
    assert c1_res.cycle_status == "CYCLE_COMPLETED"
    prior_card_id = c1_res.production_card_ids[0]
    prior_card = CoreJournalReader(a_leg / "decision.sqlite").cards(symbol="BTCUSDT")[0]
    # Prove actual frozen B2 producer semantics: evaluated_ms == publication visible_ms < cycle_ms, no cycle_id.
    assert int(prior_card["evaluated_ms"]) < c1_ms < c2_ms
    assert "cycle_id" not in prior_card and "cycle_ms" not in prior_card

    orig_inspect = mgr_a.inspect_mid_cycle_state
    calls = 0

    def _kill_right_after_cycle_started(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise _SimulatedProcessKill("SIGKILL_BEFORE_FIRST_SYMBOL")
        return orig_inspect(*args, **kwargs)

    mgr_a.inspect_mid_cycle_state = _kill_right_after_cycle_started  # type: ignore[method-assign]
    try:
        rt_a.run_cycle(c2_ms, now_utc=now_utc, symbols=("BTCUSDT", "ETHUSDT"))
    except _SimulatedProcessKill:
        pass
    finally:
        mgr_a.inspect_mid_cycle_state = orig_inspect  # type: ignore[method-assign]

    c2_started = [
        e for e in CycleReceiptReaderV2(cycle_receipt_store_path(a_sh)).events()
        if e["boundary_identity"]["cycle_ms"] == c2_ms
    ]
    assert [e["status"] for e in c2_started] == ["CYCLE_STARTED"]
    base_meta = c2_started[0]["reconciliation_detail"]["legacy_recovery_baseline"]
    assert base_meta["schema"] == LEGACY_RECOVERY_BASELINE_SCHEMA
    assert base_meta["per_step"]["ELIGIBLE:B2_TREND_SETUP_V1@1:BTCUSDT"]["pre_existing_expected_card_present"] is True
    assert len(CoreJournalReader(a_leg / "decision.sqlite").cards()) == 1

    c2_gen = CausalAdapterInputProvider(
        evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
    ).acquire(cycle_ms=c2_ms, symbols=("BTCUSDT", "ETHUSDT"))
    c2_id = c2_started[0]["cycle_id"]
    rec_a1 = rt_a.reconcile_cycle(c2_id, original_generation=c2_gen, now_utc=now_utc)
    assert rec_a1.cycle_status == "CYCLE_RECOVERY_HALTED"
    assert rec_a1.halt_classification == "RECOVERY_AMBIGUOUS_STATE"
    assert rec_a1.halt_error_code == "RECOVERY_LEGACY_PRIOR_CYCLE_CARD_AMBIGUOUS"
    assert rec_a1.publication_suppressed is True
    assert rec_a1.logical_publication_id is None
    assert rec_a1.production_card_ids == ()
    assert prior_card_id not in rec_a1.production_card_ids
    assert [s["symbol"] for s in rec_a1.pending_steps] == ["BTCUSDT", "ETHUSDT"]
    # Zero duplicate or extra legacy commits!
    assert len(CoreJournalReader(a_leg / "decision.sqlite").cards()) == 1
    with pytest.raises(RuntimeExecutionError, match="CYCLE_NOT_PUBLISHABLE"):
        rt_a.verify_cycle_publishable(c2_id, now_utc=now_utc)

    # Repeated reconcile on halted ambiguous cycle is idempotent (zero new receipt or journal rows).
    rc_count_after_a1 = len(CycleReceiptReaderV2(cycle_receipt_store_path(a_sh)).events())
    rec_a2 = rt_a.reconcile_cycle(c2_id, original_generation=c2_gen, now_utc=now_utc)
    assert rec_a2.cycle_status == "CYCLE_RECOVERY_HALTED"
    assert rec_a2.halt_error_code == "RECOVERY_LEGACY_PRIOR_CYCLE_CARD_AMBIGUOUS"
    assert rec_a2.cycle_receipt_id == rec_a1.cycle_receipt_id
    assert len(CycleReceiptReaderV2(cycle_receipt_store_path(a_sh)).events()) == rc_count_after_a1
    assert len(CoreJournalReader(a_leg / "decision.sqlite").cards()) == 1

    # --- Case 2: Standalone pre-existing Engine card (NOT in cycle_receipts_v2.sqlite) sharing pub ---
    b_cfg, b_leg, b_sh = (
        _private_dir(tmp_path / "a01_2_cfg"),
        _private_dir(tmp_path / "a01_2_leg"),
        _private_dir(tmp_path / "a01_2_sh"),
    )
    s2, a2, cf2, r2, f2 = _write_bound_artifacts(b_cfg, doc, now_utc=now_utc, approval_id="p2c-a2")
    ext_eth = Engine(
        CausalAdapter(ev_path, lineage_origin=ORIGIN_FIXTURE),
        Journal(b_leg / "decision.sqlite", create=True, policy=DEFAULT_POLICY),
    ).evaluate("ETHUSDT", scan=pub["scan"])
    rt_b = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=SelectionManager(
            selection_path=s2,
            approval_path=a2,
            config_path=cf2,
            release_manifest_path=r2,
            feishu_config_path=f2,
            require_owner_only_mode=True,
        ),
        input_provider=CausalAdapterInputProvider(
            evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
        ),
        shadow_root=b_sh,
        legacy_state_dir=b_leg,
    )
    with pytest.raises(JournalV2Error, match="CYCLE_RECEIPT_PERSISTENCE_FAILED"):
        rt_b.run_cycle(
            c2_ms,
            now_utc=now_utc,
            symbols=("BTCUSDT", "ETHUSDT"),
            receipt_before_commit_hooks={
                ("STEP_COMMITTED", "BTCUSDT"): lambda: (_ for _ in ()).throw(RuntimeError("CRASH_AFTER_BTC"))
            },
        )
    b_unres = CycleReceiptReaderV2(cycle_receipt_store_path(b_sh)).latest_unresolved_cycle()
    assert b_unres is not None
    rec_b = rt_b.reconcile_cycle(b_unres["cycle_id"], original_generation=c2_gen, now_utc=now_utc)
    assert rec_b.cycle_status == "CYCLE_RECOVERY_HALTED"
    assert rec_b.halt_error_code == "RECOVERY_LEGACY_PRIOR_CYCLE_CARD_AMBIGUOUS"
    assert rec_b.publication_suppressed is True
    assert rec_b.production_card_ids == ()
    assert ext_eth["card_id"] not in rec_b.production_card_ids
    # BTCUSDT committed in Cycle 2 is preserved in completed_steps; ETHUSDT stays pending (not misattributed!).
    assert [s["symbol"] for s in rec_b.completed_steps] == ["BTCUSDT"]
    assert [s["symbol"] for s in rec_b.pending_steps] == ["ETHUSDT"]

    # --- Case 3: Unbaselined CYCLE_STARTED (no legacy_recovery_baseline) with unique unreceipted card ->
    # NEVER silently infers identity solely from source SHA + evaluated_ms <= cycle_ms + uniqueness! ---
    u_cfg, u_leg, u_sh = (
        _private_dir(tmp_path / "a01_3_cfg"),
        _private_dir(tmp_path / "a01_3_leg"),
        _private_dir(tmp_path / "a01_3_sh"),
    )
    s3, a3, cf3, r3, f3 = _write_bound_artifacts(u_cfg, doc, now_utc=now_utc, approval_id="p2c-a3")
    Engine(
        CausalAdapter(ev_path, lineage_origin=ORIGIN_FIXTURE),
        Journal(u_leg / "decision.sqlite", create=True, policy=DEFAULT_POLICY),
    ).evaluate("BTCUSDT", scan=pub["scan"])
    u_mgr = SelectionManager(
        selection_path=s3,
        approval_path=a3,
        config_path=cf3,
        release_manifest_path=r3,
        feishu_config_path=f3,
        require_owner_only_mode=True,
    )
    u_snap = u_mgr.reload_at_cycle_boundary(cycle_ms=c2_ms, now_utc=now_utc)
    u_boundary = build_cycle_boundary_identity(
        u_snap,
        cycle_ms=c2_gen.cycle_ms,
        bar_cutoff_ms=c2_gen.bar_cutoff_ms,
        generation_id=c2_gen.generation_id,
        source_publication_sha256=c2_gen.source_publication_sha256,
        evidence_lane=c2_gen.evidence_lane,
        source_origin=c2_gen.source_origin,
        planned_steps=(
            ("ELIGIBLE", "B2_TREND_SETUP_V1", "1", "BTCUSDT"),
            ("ELIGIBLE", "B2_TREND_SETUP_V1", "1", "ETHUSDT"),
        ),
    )
    u_store = CycleReceiptStoreV2(cycle_receipt_store_path(u_sh), create=True)
    u_store.append_event(
        boundary_dict=u_boundary.to_canonical_dict(),
        status="CYCLE_STARTED",
        completed_steps=(),
        pending_steps=[
            {"lane": "ELIGIBLE", "strategy_id": "B2_TREND_SETUP_V1", "strategy_version": "1", "symbol": "BTCUSDT"},
            {"lane": "ELIGIBLE", "strategy_id": "B2_TREND_SETUP_V1", "strategy_version": "1", "symbol": "ETHUSDT"},
        ],
        committed_card_ids=(),
        production_card_ids=(),
        publication_suppressed=True,
        logical_publication_id=None,
        reconciliation_detail=None,  # explicitly unbaselined!
    )
    rt_u = StrategyRuntime(
        catalog=DEFAULT_STRATEGY_CATALOG,
        selection_manager=u_mgr,
        input_provider=CausalAdapterInputProvider(
            evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda _ms: pub["scan"]
        ),
        shadow_root=u_sh,
        legacy_state_dir=u_leg,
    )
    rec_u = rt_u.reconcile_cycle(u_boundary.cycle_id, original_generation=c2_gen, now_utc=now_utc)
    assert rec_u.cycle_status == "CYCLE_RECOVERY_HALTED"
    assert rec_u.halt_error_code == "RECOVERY_LEGACY_UNPROVEN_CARD_AMBIGUOUS"
    assert rec_u.publication_suppressed is True
    assert rec_u.production_card_ids == ()
    assert len(CoreJournalReader(u_leg / "decision.sqlite").cards()) == 1


def test_p2_closeout_exact_legacy_recovery_matrix_all_commit_ambiguity_and_approval_cases(
    tmp_path: Path,
) -> None:
    """P2-Closeout A02: Exact current commit, no-commit, crash-after-commit, prior receipt, multiple/mismatch ambiguity, idempotence, approval guard, and B2 parity."""
    now_utc = datetime(2026, 11, 29, 2, 0, tzinfo=UTC)
    ev_dir = _private_dir(tmp_path / "p2c_a02_ev")
    clock = FixtureClock(VENUE_START_MS)
    ev_path = ev_dir / "market_evidence.sqlite"
    ledger = BudgetLedger(ev_path, clock=clock, boot="p2c-a02")
    pub1 = collect(ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock), origin=ORIGIN_FIXTURE)
    clock.advance(900_000)
    pub2 = collect(ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock), origin=ORIGIN_FIXTURE)
    clock.advance(900_000)
    pub3 = collect(ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock), origin=ORIGIN_FIXTURE)

    c1_ms = ((pub1["as_of_ms"] // 900_000) + 1) * 900_000
    c2_ms = ((pub2["as_of_ms"] // 900_000) + 1) * 900_000
    c3_ms = ((pub3["as_of_ms"] // 900_000) + 1) * 900_000
    assert c1_ms < c2_ms < c3_ms
    scan_by_ms = {c1_ms: pub1["scan"], c2_ms: pub2["scan"], c3_ms: pub3["scan"]}

    doc = build_selection_document(
        selection_id="p2c-a02-gen1",
        generation=1,
        eligible_entry_key=("B2_TREND_SETUP_V1", "1"),
        eligible_symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        shadow_entries=((("SYNTHETIC_SHADOW_NOOP_V1", "1"), ("BTCUSDT",)),),
    )

    def _make_rt(tag: str) -> tuple[StrategyRuntime, Path, Path, Path, SelectionManager]:
        cfg_d = _private_dir(tmp_path / f"{tag}_cfg")
        leg_d = _private_dir(tmp_path / f"{tag}_leg")
        sh_d = _private_dir(tmp_path / f"{tag}_sh")
        s, a, cf, r, f = _write_bound_artifacts(cfg_d, doc, now_utc=now_utc, approval_id="p2c-a02-a1")
        mgr = SelectionManager(
            selection_path=s,
            approval_path=a,
            config_path=cf,
            release_manifest_path=r,
            feishu_config_path=f,
            require_owner_only_mode=True,
        )
        rt = StrategyRuntime(
            catalog=DEFAULT_STRATEGY_CATALOG,
            selection_manager=mgr,
            input_provider=CausalAdapterInputProvider(
                evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda ms: scan_by_ms[ms]
            ),
            shadow_root=sh_d,
            legacy_state_dir=leg_d,
        )
        return rt, cfg_d, leg_d, sh_d, mgr

    # Control clean uninterrupted run across c1 -> c2 for exact parity comparison.
    ctrl_rt, _, _, _, _ = _make_rt("ctrl")
    ctrl_c1 = ctrl_rt.run_cycle(c1_ms, now_utc=now_utc)
    ctrl_c2 = ctrl_rt.run_cycle(c2_ms, now_utc=now_utc)
    assert ctrl_c1.cycle_status == "CYCLE_COMPLETED"
    assert ctrl_c2.cycle_status == "CYCLE_COMPLETED"

    gen_c2 = CausalAdapterInputProvider(
        evidence_db=ev_path, lineage_origin=ORIGIN_FIXTURE, scan_resolver=lambda ms: scan_by_ms[ms]
    ).acquire(cycle_ms=c2_ms, symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"))

    # --- 1. Exact current commit + Crash after commit before STEP_COMMITTED (with prior Cycle 1 history!) ---
    rt1, cfg1, leg1, sh1, _ = _make_rt("exact_crash")
    rt1.run_cycle(c1_ms, now_utc=now_utc)
    assert len(CoreJournalReader(leg1 / "decision.sqlite").cards()) == 3
    with pytest.raises(JournalV2Error, match="CYCLE_RECEIPT_PERSISTENCE_FAILED"):
        rt1.run_cycle(
            c2_ms,
            now_utc=now_utc,
            receipt_before_commit_hooks={
                ("STEP_COMMITTED", "BTCUSDT"): lambda: (_ for _ in ()).throw(RuntimeError("CRASH_C2_BTC"))
            },
        )
    # decision.sqlite now has 3 cards from c1 + 1 exact new BTCUSDT card from c2 (evaluated_ms < c2_ms).
    assert len(CoreJournalReader(leg1 / "decision.sqlite").cards()) == 4
    rec1 = rt1.reconcile_cycle(original_generation=gen_c2, now_utc=now_utc)
    assert rec1.cycle_status == "CYCLE_RECOVERED_COMPLETED"
    assert rec1.final_publication_approved is True
    assert rec1.publication_suppressed is False
    assert rec1.production_card_ids == ctrl_c2.production_card_ids
    assert rec1.logical_publication_id == ctrl_c2.logical_publication_id
    assert len(CoreJournalReader(leg1 / "decision.sqlite").cards()) == 6
    # Repeated reconcile is 100% idempotent with zero new writes.
    rc1_cnt = len(CycleReceiptReaderV2(cycle_receipt_store_path(sh1)).events())
    rec1_rep = rt1.reconcile_cycle(rec1.cycle_id, now_utc=now_utc)
    assert rec1_rep.logical_publication_id == rec1.logical_publication_id
    assert rec1_rep.cycle_receipt_id == rec1.cycle_receipt_id
    assert len(CycleReceiptReaderV2(cycle_receipt_store_path(sh1)).events()) == rc1_cnt
    # Frozen B2 replay parity intact across all symbols!
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        assert (
            LegacyB2Adapter.replay_legacy_with_adapter(
                CausalAdapter(ev_path, lineage_origin=ORIGIN_FIXTURE), leg1 / "decision.sqlite", symbol=sym
            )["status"]
            == "REPLAY_MATCH"
        )
    # Final approval guard enforced on visibility after recovery (expiry & bound-file drift).
    with pytest.raises(SelectionError, match="APPROVAL_EXPIRED_OR_NOT_YET_VALID"):
        rt1.verify_cycle_publishable(rec1.cycle_id, now_utc=now_utc + timedelta(days=60))
    atomic_publish_json(cfg1 / "config.json", {"transport_profile": {"mode": "DIRECT"}, "drifted": True}, mode=0o600)
    with pytest.raises(SelectionError, match="APPROVAL_ARTIFACT_HASH_MISMATCH"):
        rt1.verify_cycle_publishable(rec1.cycle_id, now_utc=now_utc)

    # --- 2. No commit (crash right after CYCLE_STARTED on fresh pub2 after pub1) -> cleanly pending & recovers ---
    rt2, cfg2, leg2, _, mgr2 = _make_rt("no_commit")
    rt2.run_cycle(c1_ms, now_utc=now_utc)
    orig_ins2 = mgr2.inspect_mid_cycle_state
    calls2 = 0

    def _kill_before_any_c2(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls2
        calls2 += 1
        if calls2 == 2:
            raise _SimulatedProcessKill("KILL_NO_COMMIT")
        return orig_ins2(*args, **kwargs)

    mgr2.inspect_mid_cycle_state = _kill_before_any_c2  # type: ignore[method-assign]
    try:
        rt2.run_cycle(c2_ms, now_utc=now_utc)
    except _SimulatedProcessKill:
        pass
    finally:
        mgr2.inspect_mid_cycle_state = orig_ins2  # type: ignore[method-assign]
    assert len(CoreJournalReader(leg2 / "decision.sqlite").cards()) == 3
    # First test final approval revoked during recovery of no-commit cycle -> blocked!
    _write_bound_artifacts(cfg2, doc, now_utc=now_utc, approval_id="p2c-rev", revoked=True)
    rec2_rev = rt2.reconcile_cycle(original_generation=gen_c2, now_utc=now_utc)
    assert rec2_rev.cycle_status == "CYCLE_RECOVERY_HALTED"
    assert rec2_rev.halt_classification == "APPROVAL_REVOKED"
    assert rec2_rev.publication_suppressed is True
    assert len(CoreJournalReader(leg2 / "decision.sqlite").cards()) == 3
    # Restore valid approval -> cleanly recovers all 3 pending symbols to exact ctrl_c2 parity!
    _write_bound_artifacts(cfg2, doc, now_utc=now_utc, approval_id="p2c-a02-a1")
    rec2_ok = rt2.reconcile_cycle(rec2_rev.cycle_id, original_generation=gen_c2, now_utc=now_utc)
    assert rec2_ok.cycle_status == "CYCLE_RECOVERED_COMPLETED"
    assert rec2_ok.production_card_ids == ctrl_c2.production_card_ids
    assert rec2_ok.logical_publication_id == ctrl_c2.logical_publication_id
    assert len(CoreJournalReader(leg2 / "decision.sqlite").cards()) == 6

    # --- 3. Multiple ambiguity: two cards (pub2 AND pub3) appended for BTCUSDT after CYCLE_STARTED ---
    rt3, _, leg3, _, mgr3 = _make_rt("multi_ambig")
    rt3.run_cycle(c1_ms, now_utc=now_utc)
    orig_ins3 = mgr3.inspect_mid_cycle_state
    calls3 = 0

    def _kill_c2_for_multi(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls3
        calls3 += 1
        if calls3 == 2:
            raise _SimulatedProcessKill("KILL_FOR_MULTI")
        return orig_ins3(*args, **kwargs)

    mgr3.inspect_mid_cycle_state = _kill_c2_for_multi  # type: ignore[method-assign]
    try:
        rt3.run_cycle(c2_ms, now_utc=now_utc)
    except _SimulatedProcessKill:
        pass
    finally:
        mgr3.inspect_mid_cycle_state = orig_ins3  # type: ignore[method-assign]
    ext_eng3 = Engine(CausalAdapter(ev_path, lineage_origin=ORIGIN_FIXTURE), Journal(leg3 / "decision.sqlite", create=False, policy=DEFAULT_POLICY))
    ext_eng3.evaluate("BTCUSDT", scan=pub2["scan"])
    ext_eng3.evaluate("BTCUSDT", scan=pub3["scan"])
    rec3 = rt3.reconcile_cycle(original_generation=gen_c2, now_utc=now_utc)
    assert rec3.cycle_status == "CYCLE_RECOVERY_HALTED"
    assert rec3.halt_error_code == "RECOVERY_AMBIGUOUS_COMMIT_CONFLICT"
    assert rec3.publication_suppressed is True
    assert rec3.production_card_ids == ()

    # --- 4. Mismatched publication/card appended after CYCLE_STARTED (pub3 committed when c2 expected pub2) ---
    rt4, _, leg4, _, mgr4 = _make_rt("mismatch_pub")
    rt4.run_cycle(c1_ms, now_utc=now_utc)
    orig_ins4 = mgr4.inspect_mid_cycle_state
    calls4 = 0

    def _kill_c2_for_mismatch(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls4
        calls4 += 1
        if calls4 == 2:
            raise _SimulatedProcessKill("KILL_FOR_MISMATCH")
        return orig_ins4(*args, **kwargs)

    mgr4.inspect_mid_cycle_state = _kill_c2_for_mismatch  # type: ignore[method-assign]
    try:
        rt4.run_cycle(c2_ms, now_utc=now_utc)
    except _SimulatedProcessKill:
        pass
    finally:
        mgr4.inspect_mid_cycle_state = orig_ins4  # type: ignore[method-assign]
    Engine(
        CausalAdapter(ev_path, lineage_origin=ORIGIN_FIXTURE),
        Journal(leg4 / "decision.sqlite", create=False, policy=DEFAULT_POLICY),
    ).evaluate("BTCUSDT", scan=pub3["scan"])
    rec4 = rt4.reconcile_cycle(original_generation=gen_c2, now_utc=now_utc)
    assert rec4.cycle_status == "CYCLE_RECOVERY_HALTED"
    assert rec4.halt_error_code == "RECOVERY_AMBIGUOUS_COMMIT_CONFLICT"
    assert rec4.publication_suppressed is True
    assert rec4.production_card_ids == ()

    # --- 5. Prior step receipt verified by exact durable card_id (valid resume + missing row fail-closed) ---
    rt5, _, leg5, _, _ = _make_rt("prior_rec")
    rt5.run_cycle(c1_ms, now_utc=now_utc)
    halt5 = rt5.run_cycle(
        c2_ms,
        now_utc=now_utc,
        before_commit_hooks={("B2_TREND_SETUP_V1", "1", "ETHUSDT"): lambda: (_ for _ in ()).throw(RuntimeError("ETH_FAULT"))},
    )
    assert halt5.cycle_status == "CYCLE_PARTIAL_HALTED"
    assert [s["symbol"] for s in halt5.completed_steps] == ["BTCUSDT"]
    rec5 = rt5.reconcile_cycle(
        halt5.cycle_id,
        expected_recovery_identity=halt5.recovery_identity,
        original_generation=gen_c2,
        now_utc=now_utc,
    )
    assert rec5.cycle_status == "CYCLE_RECOVERED_COMPLETED"
    assert rec5.production_card_ids == ctrl_c2.production_card_ids
    assert len(CoreJournalReader(leg5 / "decision.sqlite").cards()) == 6

    # Prior step receipt whose referenced legacy decision.sqlite was removed -> RECOVERY_COMMITTED_ROW_MISSING!
    rt6, _, leg6, _, _ = _make_rt("prior_missing")
    halt6 = rt6.run_cycle(
        c2_ms,
        now_utc=now_utc,
        before_commit_hooks={("B2_TREND_SETUP_V1", "1", "ETHUSDT"): lambda: (_ for _ in ()).throw(RuntimeError("ETH_FAULT"))},
    )
    assert halt6.cycle_status == "CYCLE_PARTIAL_HALTED"
    (leg6 / "decision.sqlite").unlink()
    rec6 = rt6.reconcile_cycle(halt6.cycle_id, original_generation=gen_c2, now_utc=now_utc)
    assert rec6.cycle_status == "CYCLE_RECOVERY_HALTED"
    assert rec6.halt_error_code == "RECOVERY_COMMITTED_ROW_MISSING"
    assert rec6.publication_suppressed is True
    assert rec6.production_card_ids == ()
