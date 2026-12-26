"""Offline regression tests for Astra R2 Slice S2: N2 (checkpoint atomicity), N6 (direct HOLD guard), N7 (pre-mutation planning validation)."""

from __future__ import annotations

import ast
import json
import runpy
import shutil
import sys
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from quant_core.execution_kernel import NS_PER_MS, AccountState
from quant_core.manifest_loader import LoadedPortfolioPlugin, ManifestLoader
from quant_core.portfolio_rebalancer import PortfolioRebalancer
from quant_core.portfolio_v2 import (
    HOLD_STRATEGY_IDS,
    ExecutionProfileSpecV2,
    PortfolioTargetDecisionV2,
)
from quant_core.rebalancer.checkpoint import _checkpoint_pair_path
from quant_core.rebalancer.planner import plan_rebalance_cycle
from quant_core.shadow_v2 import PortfolioShadowLaneV2
from quant_core.strategy_contracts import (
    DAY_MS,
    HOUR_MS,
    StrategyContractError,
    canonical_encode,
)

_V4_HELPERS = runpy.run_path(str(Path(__file__).with_name("test_v4_manifest_rebalancer.py")))
BASE_MS = _V4_HELPERS["BASE_MS"]
_btc100_filter_resolver = _V4_HELPERS["_btc100_filter_resolver"]
_make_frame = _V4_HELPERS["_make_frame"]
_write_mock_strategy = _V4_HELPERS["_write_mock_strategy"]

_MARKS = {"ETHUSDT": Decimal("3000"), "SOLUSDT": Decimal("150")}


def _build_two_cycle_rebalancer(
    root: Path,
    *,
    ledger_jsonl_path: Path | None = None,
) -> tuple[LoadedPortfolioPlugin, PortfolioRebalancer]:
    m_path, _, _ = _write_mock_strategy(
        root,
        strategy_id="CRASH_RECOVER_TEST",
        plugin_filename="mock.py",
        schedule=[
            {"ETHUSDT": "0.50", "SOLUSDT": "0.40"},
            {"ETHUSDT": "0.35", "SOLUSDT": "-0.30"},
            {"ETHUSDT": "0.35", "SOLUSDT": "-0.30"},
        ],
        symbols=("ETHUSDT", "SOLUSDT"),
        execution_profile=ExecutionProfileSpecV2(
            deadband_abs=Decimal("0"),
            deadband_rel=Decimal("0"),
        ),
    )
    loaded = ManifestLoader().load(m_path)
    rb = PortfolioRebalancer(
        loaded,
        initial_cash=Decimal("1000"),
        start_ms=BASE_MS - HOUR_MS,
        filter_resolver=_btc100_filter_resolver,
        impact_bps=Decimal("2"),
        ledger_jsonl_path=ledger_jsonl_path,
    )
    return loaded, rb


# ---------------------------------------------------------------------------
# Pure-Stdlib Core Lock Verification
# ---------------------------------------------------------------------------


def test_s2_touched_core_modules_remain_pure_stdlib() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    targets = (
        repo_root / "packages/quant_core/src/quant_core/rebalancer/checkpoint.py",
        repo_root / "packages/quant_core/src/quant_core/rebalancer/engine.py",
        repo_root / "packages/quant_core/src/quant_core/rebalancer/planner.py",
        repo_root / "packages/quant_core/src/quant_core/shadow/portfolio_lane.py",
    )
    allowed_internal = {"quant_core", "quant_transport", "quant_runtime"}
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    pkg = alias.name.split(".")[0]
                    assert pkg in sys.stdlib_module_names or pkg in allowed_internal, (
                        f"Forbidden import {alias.name!r} in {path}"
                    )
                    assert pkg != "quant_research"
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    continue
                pkg = (node.module or "").split(".")[0]
                assert pkg in sys.stdlib_module_names or pkg in allowed_internal, (
                    f"Forbidden import-from {node.module!r} in {path}"
                )
                assert pkg != "quant_research"


# ---------------------------------------------------------------------------
# N2: Standalone Checkpoint / Ledger Atomicity & Cryptographic Binding
# ---------------------------------------------------------------------------


def test_n2_interrupted_ledger_replace_fails_closed_never_mixed_ready(tmp_path: Path) -> None:
    """Reproduce Astra crash(): interrupt ledger.jsonl replace during cycle 2 save."""
    loaded, rb = _build_two_cycle_rebalancer(tmp_path / "strat")
    ck = tmp_path / "state.json"
    ledger = tmp_path / "ledger.jsonl"

    rb.run_cycle(_make_frame(BASE_MS, _MARKS))
    rb.save_checkpoint(ck, ledger_jsonl_path=ledger)
    cycle1_ledger_bytes = ledger.read_bytes()

    # Exact canonical wire compatibility: state.json has zero extra keys.
    assert json.loads(ck.read_text(encoding="utf-8")) == json.loads(
        canonical_encode(rb.checkpoint())
    )

    rb.run_cycle(_make_frame(BASE_MS + HOUR_MS, _MARKS))
    expected_cycle2_cash = rb.engine.cash
    expected_cycle2_pos = dict(rb.engine.positions)

    orig_replace = Path.replace

    def _fail_ledger_replace(src: Path, dest: Path) -> Path:
        if dest == ledger:
            raise OSError("synthetic interruption")
        return orig_replace(src, dest)

    with (
        patch.object(Path, "replace", _fail_ledger_replace),
        pytest.raises(OSError, match="synthetic interruption"),
    ):
        rb.save_checkpoint(ck, ledger_jsonl_path=ledger)

    assert ledger.read_bytes() == cycle1_ledger_bytes

    # Interrupted save MUST be rejected fail-closed on restore.
    with pytest.raises(StrategyContractError) as exc_info:
        PortfolioRebalancer.restore_from_files(
            loaded,
            checkpoint_path=ck,
            ledger_jsonl_path=ledger,
            filter_resolver=_btc100_filter_resolver,
            impact_bps=Decimal("2"),
        )
    assert exc_info.value.code == "CHECKPOINT_LEDGER_MISMATCH"

    # Subsequent clean save succeeds and restores Cycle 2 with 0-diff READY.
    rb.save_checkpoint(ck, ledger_jsonl_path=ledger)
    restored = PortfolioRebalancer.restore_from_files(
        loaded,
        checkpoint_path=ck,
        ledger_jsonl_path=ledger,
        filter_resolver=_btc100_filter_resolver,
        impact_bps=Decimal("2"),
    )
    assert restored.cycle_count == 2
    assert restored.engine.cash == expected_cycle2_cash
    assert restored.engine.positions == expected_cycle2_pos
    rec = restored.engine.run_restart_recovery(
        restored.build_observed_snapshot(checkpoint_ns=(BASE_MS + HOUR_MS + 1_000) * NS_PER_MS)
    )
    assert rec.zero_diff is True
    assert rec.final_account_state == AccountState.READY


def test_n2_interrupted_checkpoint_replace_fails_closed(tmp_path: Path) -> None:
    """Reverse interruption: ledger.jsonl replaced to cycle 2, state.json replace fails."""
    loaded, rb = _build_two_cycle_rebalancer(tmp_path / "strat")
    ck = tmp_path / "state.json"
    ledger = tmp_path / "ledger.jsonl"

    rb.run_cycle(_make_frame(BASE_MS, _MARKS))
    rb.save_checkpoint(ck, ledger_jsonl_path=ledger)
    rb.run_cycle(_make_frame(BASE_MS + HOUR_MS, _MARKS))

    orig_replace = Path.replace

    def _fail_ckpt_replace(src: Path, dest: Path) -> Path:
        if dest == ck:
            raise OSError("synthetic checkpoint interruption")
        return orig_replace(src, dest)

    with (
        patch.object(Path, "replace", _fail_ckpt_replace),
        pytest.raises(OSError, match="synthetic checkpoint interruption"),
    ):
        rb.save_checkpoint(ck, ledger_jsonl_path=ledger)

    with pytest.raises(StrategyContractError) as exc_info:
        PortfolioRebalancer.restore_from_files(
            loaded,
            checkpoint_path=ck,
            ledger_jsonl_path=ledger,
            filter_resolver=_btc100_filter_resolver,
            impact_bps=Decimal("2"),
        )
    assert exc_info.value.code == "CHECKPOINT_LEDGER_MISMATCH"


def test_n2_torn_pairs_in_both_directions_rejected_with_and_without_sidecar(
    tmp_path: Path,
) -> None:
    """Both ck2+ledger1 and ck1+ledger2 fail closed even when sidecar is absent (legacy mode)."""
    loaded, rb = _build_two_cycle_rebalancer(tmp_path / "strat")
    ck1 = tmp_path / "c1/state.json"
    l1 = tmp_path / "c1/ledger.jsonl"
    ck2 = tmp_path / "c2/state.json"
    l2 = tmp_path / "c2/ledger.jsonl"

    rb.run_cycle(_make_frame(BASE_MS, _MARKS))
    rb.save_checkpoint(ck1, ledger_jsonl_path=l1)
    rb.run_cycle(_make_frame(BASE_MS + HOUR_MS, _MARKS))
    rb.save_checkpoint(ck2, ledger_jsonl_path=l2)

    # With sidecar present: ck2 + l1 and ck1 + l2 both fail closed.
    for ck_path, l_path in ((ck2, l1), (ck1, l2)):
        with pytest.raises(StrategyContractError) as exc_info:
            PortfolioRebalancer.restore_from_files(
                loaded,
                checkpoint_path=ck_path,
                ledger_jsonl_path=l_path,
                filter_resolver=_btc100_filter_resolver,
                impact_bps=Decimal("2"),
            )
        assert exc_info.value.code == "CHECKPOINT_LEDGER_MISMATCH"

    # Copied clean ledger at a different path (like wire_clean) restores cleanly with sidecar!
    copied_l2 = tmp_path / "copied-l2.jsonl"
    shutil.copyfile(l2, copied_l2)
    restored_copy = PortfolioRebalancer.restore_from_files(
        loaded,
        checkpoint_path=ck2,
        ledger_jsonl_path=copied_l2,
        filter_resolver=_btc100_filter_resolver,
        impact_bps=Decimal("2"),
    )
    assert canonical_encode(restored_copy.checkpoint()) == ck2.read_text(encoding="utf-8")

    # Legacy mode (no sidecar): clean pair restores cleanly, torn pairs in BOTH directions fail closed!
    _checkpoint_pair_path(ck1).unlink()
    _checkpoint_pair_path(ck2).unlink()

    legacy_ok = PortfolioRebalancer.restore_from_files(
        loaded,
        checkpoint_path=ck2,
        ledger_jsonl_path=l2,
        filter_resolver=_btc100_filter_resolver,
        impact_bps=Decimal("2"),
    )
    assert canonical_encode(legacy_ok.checkpoint()) == ck2.read_text(encoding="utf-8")

    for ck_path, l_path in ((ck2, l1), (ck1, l2)):
        with pytest.raises(StrategyContractError) as exc_info:
            PortfolioRebalancer.restore_from_files(
                loaded,
                checkpoint_path=ck_path,
                ledger_jsonl_path=l_path,
                filter_resolver=_btc100_filter_resolver,
                impact_bps=Decimal("2"),
            )
        assert exc_info.value.code == "CHECKPOINT_LEDGER_MISMATCH"


def test_n2_tampered_sidecar_or_appended_ledger_rejected(tmp_path: Path) -> None:
    loaded, rb = _build_two_cycle_rebalancer(tmp_path / "strat")
    ck = tmp_path / "state.json"
    ledger = tmp_path / "ledger.jsonl"

    rb.run_cycle(_make_frame(BASE_MS, _MARKS))
    rb.save_checkpoint(ck, ledger_jsonl_path=ledger)

    # Corrupt sidecar JSON -> fail closed.
    pair_path = _checkpoint_pair_path(ck)
    orig_pair = pair_path.read_text(encoding="utf-8")
    pair_path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(StrategyContractError) as exc_info:
        PortfolioRebalancer.restore_from_files(
            loaded,
            checkpoint_path=ck,
            ledger_jsonl_path=ledger,
            filter_resolver=_btc100_filter_resolver,
            impact_bps=Decimal("2"),
        )
    assert exc_info.value.code == "CHECKPOINT_LEDGER_MISMATCH"

    # Restore valid sidecar, then tamper ledger with a truncated tail line -> fail closed.
    pair_path.write_text(orig_pair, encoding="utf-8")
    orig_ledger = ledger.read_text(encoding="utf-8")
    ledger.write_text(orig_ledger + '{"event_stream":"order_events"', encoding="utf-8")
    with pytest.raises(StrategyContractError) as exc_info:
        PortfolioRebalancer.restore_from_files(
            loaded,
            checkpoint_path=ck,
            ledger_jsonl_path=ledger,
            filter_resolver=_btc100_filter_resolver,
            impact_bps=Decimal("2"),
        )
    assert exc_info.value.code == "CHECKPOINT_LEDGER_MISMATCH"


# ---------------------------------------------------------------------------
# N6: Direct Core HOLD Intake Guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("hold_id", sorted(HOLD_STRATEGY_IDS))
def test_n6_direct_core_entry_points_reject_hold_ids(tmp_path: Path, hold_id: str) -> None:
    """Reproduce Astra edges.synthetic_hold: raw plugin stubs bypass ManifestLoader but MUST fail closed."""
    m_path, plugin_path, manifest = _write_mock_strategy(
        tmp_path / hold_id,
        strategy_id=hold_id,
        plugin_filename="stub.py",
        weights={},
        governance_ceiling="SHADOW_ONLY",
    )
    stub = runpy.run_path(str(plugin_path))["PortfolioPlugin"](manifest)
    lane = PortfolioShadowLaneV2(tmp_path / "score.sqlite")

    # 1. PortfolioShadowLaneV2.register(raw stub)
    with pytest.raises(StrategyContractError) as exc_shadow:
        lane.register(stub)
    assert exc_shadow.value.code == "STRATEGY_ON_HOLD"
    assert lane.registered_manifests == ()

    # 2. PortfolioRebalancer(raw stub)
    with pytest.raises(StrategyContractError) as exc_reb:
        PortfolioRebalancer(stub)
    assert exc_reb.value.code == "STRATEGY_ON_HOLD"

    # 3. Forged LoadedPortfolioPlugin bypassing ManifestLoader
    forged = LoadedPortfolioPlugin(
        manifest=manifest,
        plugin=stub,
        artifact_path=plugin_path,
        verified_spec_sha256=manifest.spec_sha256,
        verified_artifact_sha256=manifest.artifact_sha256,
        manifest_path=m_path,
    )
    with pytest.raises(StrategyContractError) as exc_shadow_forged:
        lane.register(forged)
    assert exc_shadow_forged.value.code == "STRATEGY_ON_HOLD"
    assert lane.registered_manifests == ()

    with pytest.raises(StrategyContractError) as exc_reb_forged:
        PortfolioRebalancer(forged)
    assert exc_reb_forged.value.code == "STRATEGY_ON_HOLD"

    # 4. PortfolioRebalancer.restore_from_files(raw stub)
    ck = tmp_path / "dummy.json"
    ck.write_text("{}", encoding="utf-8")
    ledger = tmp_path / "dummy.jsonl"
    ledger.write_text("", encoding="utf-8")
    with pytest.raises(StrategyContractError) as exc_restore:
        PortfolioRebalancer.restore_from_files(stub, checkpoint_path=ck, ledger_jsonl_path=ledger)
    assert exc_restore.value.code == "STRATEGY_ON_HOLD"


# ---------------------------------------------------------------------------
# N7: Pre-Mutation Planning Validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("cycle_idx", [0, 1])
def test_n7_filter_fault_leaves_accounting_unchanged_and_retry_matches_clean(
    tmp_path: Path, cycle_idx: int
) -> None:
    """Reproduce Astra faults(): 3rd filter_resolver call raises with funding on open position."""
    loaded_ref, ref = _build_two_cycle_rebalancer(tmp_path / "ref")
    del loaded_ref
    _, test_rb = _build_two_cycle_rebalancer(tmp_path / "test")

    if cycle_idx == 1:
        for rb in (ref, test_rb):
            rb.run_cycle(_make_frame(BASE_MS, _MARKS))

    frame = _make_frame(BASE_MS + cycle_idx * HOUR_MS, _MARKS)
    funding = (
        [(BASE_MS + HOUR_MS, "ETHUSDT", Decimal(".0001"), Decimal("3000"))]
        if cycle_idx == 1
        else []
    )
    clean = ref.run_cycle(frame, funding=funding)

    before_ckpt = test_rb.checkpoint()
    before_cash = test_rb.engine.cash
    before_cycles = test_rb.cycle_count
    before_funding_events = len(test_rb.engine.ledger.funding_events)

    calls = 0

    def _fail_third(sym: str, ts_ms: int):
        nonlocal calls
        calls += 1
        if calls > 2:
            raise RuntimeError("synthetic filter fault")
        return _btc100_filter_resolver(sym, ts_ms)

    with (
        patch.object(test_rb, "filter_resolver", _fail_third),
        pytest.raises(RuntimeError, match="synthetic filter fault"),
    ):
        test_rb.run_cycle(frame, funding=funding)

    assert test_rb.engine.cash == before_cash
    assert test_rb.cycle_count == before_cycles
    assert len(test_rb.engine.ledger.funding_events) == before_funding_events
    assert [k for k, v in test_rb.checkpoint().items() if before_ckpt[k] != v] == []

    retry = test_rb.run_cycle(frame, funding=funding)
    assert retry == clean
    if cycle_idx == 1:
        assert clean.funding_usdt == Decimal("-0.0498000")
        assert retry.funding_usdt == Decimal("-0.0498000")
    assert canonical_encode(ref.checkpoint()) == canonical_encode(test_rb.checkpoint())


def test_n7_direct_rebalance_decision_fault_across_day_rollover_and_funding_no_mutation(
    tmp_path: Path,
) -> None:
    """Direct rebalance_decision fault on 2nd symbol leaves rollover, marks, funding, and daily untouched."""
    loaded, rb = _build_two_cycle_rebalancer(tmp_path / "direct")
    rb.run_cycle(_make_frame(BASE_MS, _MARKS))

    before_ckpt = rb.checkpoint()
    before_cash = rb.engine.cash
    before_utc_day = rb.engine.last_utc_day
    before_last_marks = dict(rb.engine.last_marks)

    next_day_ms = BASE_MS + DAY_MS + HOUR_MS
    new_marks = {"ETHUSDT": Decimal("3100"), "SOLUSDT": Decimal("160")}
    dec = PortfolioTargetDecisionV2(
        strategy_id=loaded.strategy_id,
        strategy_version=loaded.strategy_version,
        spec_sha256=loaded.spec_sha256,
        decision_ms=next_day_ms,
        target_weights={"ETHUSDT": Decimal("0.40"), "SOLUSDT": Decimal("-0.20")},
    )
    funding = [(next_day_ms, "ETHUSDT", Decimal(".0001"), Decimal("3100"))]

    calls = 0

    def _fail_second(sym: str, ts_ms: int):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("second symbol filter fault")
        return _btc100_filter_resolver(sym, ts_ms)

    with (
        patch.object(rb, "filter_resolver", _fail_second),
        pytest.raises(RuntimeError, match="second symbol filter fault"),
    ):
        rb.rebalance_decision(dec, marks=new_marks, funding=funding, now_ms=next_day_ms)

    assert rb.engine.cash == before_cash
    assert rb.engine.last_utc_day == before_utc_day
    assert rb.engine.last_marks == before_last_marks
    assert rb.checkpoint() == before_ckpt

    # Invalid stop_extrema also fails before any mutation.
    with pytest.raises(StrategyContractError, match="INVALID_STOP_EXTREMA_ORDER"):
        rb.rebalance_decision(
            dec,
            marks=new_marks,
            funding=funding,
            now_ms=next_day_ms,
            stop_extrema={"ETHUSDT": (Decimal("3200"), Decimal("3100"))},
        )
    assert rb.engine.cash == before_cash
    assert rb.engine.last_utc_day == before_utc_day
    assert rb.checkpoint() == before_ckpt


def test_n7_plan_rebalance_cycle_direct_fault_no_partial_suppressed_mutation(
    tmp_path: Path,
) -> None:
    """Direct plan_rebalance_cycle pre-resolves all filters before mutating suppressed counters."""
    loaded, rb = _build_two_cycle_rebalancer(tmp_path / "planner")
    dec = PortfolioTargetDecisionV2(
        strategy_id=loaded.strategy_id,
        strategy_version=loaded.strategy_version,
        spec_sha256=loaded.spec_sha256,
        decision_ms=BASE_MS,
        target_weights={"ETHUSDT": Decimal("0.50"), "SOLUSDT": Decimal("0.40")},
    )

    def _fail_sol(sym: str, ts_ms: int):
        del ts_ms
        if sym == "SOLUSDT":
            raise RuntimeError("sol filter unavailable")
        # Returns None (FILTER_UNAVAILABLE) for ETHUSDT if not pre-resolved.

    rb.filter_resolver = _fail_sol
    from quant_core.rebalancer.models import _DailyStats

    daily = _DailyStats(
        utc_day=BASE_MS // DAY_MS,
        start_equity_usdt=Decimal("1000"),
        end_equity_usdt=Decimal("1000"),
    )
    with pytest.raises(RuntimeError, match="sol filter unavailable"):
        plan_rebalance_cycle(
            rb,
            decision=dec,
            all_symbols=["ETHUSDT", "SOLUSDT"],
            effective_weights={"ETHUSDT": Decimal("0.50"), "SOLUSDT": Decimal("0.40")},
            parsed_marks=_MARKS,
            equity_before=Decimal("1000"),
            max_leg_cap=Decimal("0.95"),
            max_gross_cap=Decimal("1.85"),
            t_ms=BASE_MS,
            daily=daily,
        )
    assert rb.suppressed_counts == {}
    assert rb.recent_suppressed == []
    assert daily.suppressed_by_symbol == {}
