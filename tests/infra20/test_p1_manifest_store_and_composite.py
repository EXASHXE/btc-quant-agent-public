"""Pure-stdlib unit tests for P1-0 ManifestStore and CompositePortfolioPlugin."""

from __future__ import annotations

import hashlib
import json
import stat
from decimal import Decimal
from pathlib import Path

import pytest

from quant_core.manifest import (
    ACTIVE_MANIFESTS_SCHEMA,
    ManifestLoadError,
    ManifestStore,
    ManifestStoreConflictError,
    ManifestStoreDocument,
    StrategyCatalogEntry,
)
from quant_core.manifest_loader import LoadedPortfolioPlugin, ManifestLoader
from quant_core.plugins.composite import (
    COMPOSITE_STRATEGY_ID,
    ActiveChildSpec,
    CompositePortfolioPlugin,
    build_active_plugin,
)
from quant_core.portfolio_rebalancer import PortfolioRebalancer
from quant_core.portfolio_v2 import (
    DEFAULT_MAX_GROSS_LEVERAGE,
    CandidateManifestV2,
    CatastropheStopSpecV2,
    ExecutionProfileSpecV2,
)
from quant_core.strategy_contracts import HOUR_MS
from quant_core.strategy_v2 import BarV2, CrossAssetFrameV2, StrategyStateV2

BASE_MS = 1_704_067_200_000  # 2024-01-01T00:00:00Z (strictly pre-Holdout)
SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")

_STUB_CODE = """
from decimal import Decimal
from quant_core.portfolio_v2 import PORTFOLIO_STATE_SYMBOL, CandidateManifestV2, PortfolioTargetDecisionV2
from quant_core.strategy_v2 import ExecutionPolicyHint, StrategyStateV2

class StubPortfolioPlugin:
    def __init__(self, manifest):
        self._manifest = manifest

    @property
    def manifest_v2(self):
        return self._manifest

    def initial_state(self, cycle_ms):
        return StrategyStateV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            symbol=PORTFOLIO_STATE_SYMBOL,
            state_version=1,
            updated_ms=cycle_ms,
            payload={"bar_count": 0, "seq": 0},
        )

    def evaluate_portfolio_v2(self, frame, *, state=None, positions=None, equity_usdt=None, filter_specs=None):
        st = state or self.initial_state(0)
        seq = int(st.payload.get("seq", 0))
        weights_seq = self._manifest.parameters["weights_seq"]
        chosen = weights_seq[min(seq, len(weights_seq) - 1)]
        w_map = {s: Decimal(str(chosen.get(s, "0"))) for s in self._manifest.symbols}
        seen_eq = str(equity_usdt) if equity_usdt is not None else None
        nxt = st.with_payload(
            {"bar_count": int(st.payload.get("bar_count", 0)) + 1, "seq": seq + 1, "last_eq": seen_eq},
            updated_ms=frame.cycle_ms,
        )
        return PortfolioTargetDecisionV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            decision_ms=frame.cycle_ms,
            target_weights=w_map,
            max_gross_leverage=self._manifest.execution_profile.max_gross_leverage,
            max_leg_leverage=self._manifest.execution_profile.max_leg_leverage,
            catastrophe_stops={},
            execution_hint=ExecutionPolicyHint("TAKER"),
            next_state=nxt,
        )
"""


def _write_stub_strategy(
    state_root: Path,
    strategy_id: str,
    weights_seq: list[dict[str, str]],
    *,
    governance_ceiling: str = "ELIGIBLE_ALLOWED",
    catastrophe_stop: CatastropheStopSpecV2 | None = None,
    execution_profile: ExecutionProfileSpecV2 | None = None,
    strategy_version: str = "1.0.0",
) -> tuple[str, CandidateManifestV2, LoadedPortfolioPlugin]:
    folder = state_root / "manifests" / strategy_id
    folder.mkdir(parents=True, exist_ok=True)
    plugin_path = folder / "stub.py"
    plugin_path.write_text(_STUB_CODE, encoding="utf-8")
    art_sha = hashlib.sha256(plugin_path.read_bytes()).hexdigest()
    manifest = CandidateManifestV2.build(
        strategy_id=strategy_id,
        strategy_version=strategy_version,
        plugin_module="stub.py",
        plugin_class="StubPortfolioPlugin",
        symbols=SYMBOLS,
        warmup_bars={"1h": 1, "5m": 1},
        parameters={"weights_seq": weights_seq},
        execution_profile=execution_profile or ExecutionProfileSpecV2(),
        catastrophe_stop=catastrophe_stop or CatastropheStopSpecV2(),
        governance_ceiling=governance_ceiling,
        artifact_sha256=art_sha,
    )
    m_path = folder / "candidate_manifest.json"
    m_path.write_text(manifest.to_json() + "\n", encoding="utf-8")
    loaded = ManifestLoader().load(m_path, observation_mode="SIMULATION")
    rel = f"{strategy_id}/candidate_manifest.json"
    return rel, manifest, loaded


def _make_frame(step: int, prices: dict[str, str] | None = None) -> CrossAssetFrameV2:
    px = prices or {"BTCUSDT": "60000", "ETHUSDT": "3000", "SOLUSDT": "150"}
    cutoff = BASE_MS + (step + 1) * HOUR_MS
    bars: dict[str, dict[str, tuple[BarV2, ...]]] = {}
    for sym in SYMBOLS:
        p = Decimal(px[sym])
        bars[sym] = {
            "1h": (BarV2(cutoff - HOUR_MS, cutoff, p, p + 1, p - 1, p, Decimal("100")),),
        }
    return CrossAssetFrameV2(
        generation_id="1" * 64,
        cycle_ms=cutoff,
        bar_cutoff_ms=cutoff,
        symbols=SYMBOLS,
        evidence_lane="SYNTHETIC",
        source_origin="test",
        source_publication_sha256="2" * 64,
        bars=bars,
    )


def _entry_from_manifest(
    rel: str,
    m: CandidateManifestV2,
    *,
    qualification: str = "QUALIFIED",
    mode: str = "INACTIVE",
    allocation: Decimal = Decimal("0"),
    dev_metrics: dict[str, str] | None = None,
) -> StrategyCatalogEntry:
    return StrategyCatalogEntry(
        strategy_id=m.strategy_id,
        strategy_version=m.strategy_version,
        manifest_path=rel,
        qualification=qualification,
        mode=mode,
        allocation=allocation,
        dev_metrics=dev_metrics,
        spec_sha256=m.spec_sha256,
        artifact_sha256=m.artifact_sha256,
        governance_ceiling=m.governance_ceiling,
    )


def test_manifest_store_atomic_write_optimistic_lock_and_legacy_read(tmp_path: Path) -> None:
    rel_a, m_a, _ = _write_stub_strategy(
        tmp_path, "example_v1", [{"BTCUSDT": "0.5"}]
    )
    rel_b, m_b, _ = _write_stub_strategy(
        tmp_path, "SP2_DEFENSIVE_RB5_R1B_3M", [{"BTCUSDT": "0.2"}]
    )

    store = ManifestStore(tmp_path)
    assert not store.exists()
    empty = store.load()
    assert empty.config_version == 0 and empty.catalog == ()

    # Register two strategies atomically with 0600 permissions and no leftover temp files.
    doc1 = store.register_strategy(
        _entry_from_manifest(rel_a, m_a, dev_metrics={"net": "12.5", "sharpe": "1.2", "drawdown": "-5.0"}),
        expected_version=0,
    )
    assert doc1.config_version == 1
    assert stat.S_IMODE(store.config_path.stat().st_mode) == 0o600
    assert not list(store.manifests_dir.glob(".active_manifests.*.tmp"))

    # Stale expected_version MUST fail closed.
    with pytest.raises(ManifestStoreConflictError) as exc_info:
        store.register_strategy(_entry_from_manifest(rel_b, m_b), expected_version=0)
    assert exc_info.value.expected_version == 0
    assert exc_info.value.actual_version == 1

    doc2 = store.register_strategy(_entry_from_manifest(rel_b, m_b), expected_version=1)
    assert doc2.config_version == 2

    # Set allocations and verify reload_required + active_config_version bump.
    doc3 = store.set_allocations(
        {"example_v1": "0.5", "SP2_DEFENSIVE_RB5_R1B_3M": "0.5"},
        expected_version=2,
        mark_reload_required=True,
    )
    assert doc3.config_version == 3
    assert doc3.active_config_version == 1
    assert doc3.reload_required is True
    assert doc3.entry_by_id("example_v1").mode == "ACTIVE"  # type: ignore[union-attr]

    # Mark reloaded clears reload_required cleanly without bumping active_config_version.
    doc4 = store.mark_reloaded(1)
    assert doc4.reload_required is False
    assert doc4.active_config_version == 1

    # Backward-compatible reader for legacy primary_manifest / shadow_manifests schema.
    legacy_root = tmp_path / "legacy"
    rel_l, m_l, _ = _write_stub_strategy(legacy_root, "example_legacy", [{"BTCUSDT": "0.1"}])
    legacy_cfg = legacy_root / "manifests" / "active_manifests.json"
    legacy_cfg.write_text(
        json.dumps(
            {
                "schema_version": ACTIVE_MANIFESTS_SCHEMA,
                "primary_manifest": rel_l,
                "shadow_manifests": [rel_l],
            }
        ),
        encoding="utf-8",
    )
    legacy_doc = ManifestStore(legacy_root).load()
    assert len(legacy_doc.catalog) == 1
    assert legacy_doc.catalog[0].strategy_id == m_l.strategy_id
    assert legacy_doc.catalog[0].mode == "ACTIVE"
    assert legacy_doc.catalog[0].allocation == Decimal("1")


def test_manifest_store_invariants_reject_hold_float_symlink_traversal_and_overalloc(
    tmp_path: Path,
) -> None:
    rel_ok, m_ok, _ = _write_stub_strategy(tmp_path, "strat_a", [{"BTCUSDT": "0.1"}])
    rel_b, m_b, _ = _write_stub_strategy(tmp_path, "strat_b", [{"BTCUSDT": "0.1"}])
    rel_sh, m_sh, _ = _write_stub_strategy(
        tmp_path, "strat_shadow_only", [{"BTCUSDT": "0.1"}], governance_ceiling="SHADOW_ONLY"
    )
    store = ManifestStore(tmp_path)

    # HOLD strategy can NEVER be SHADOW, ACTIVE, or receive positive allocation.
    for bad_mode, bad_alloc in (("SHADOW", Decimal("0")), ("ACTIVE", Decimal("0.1"))):
        with pytest.raises(ManifestLoadError, match="STRATEGY_ON_HOLD"):
            StrategyCatalogEntry(
                strategy_id="SP2_ALPHA_SC4_R1B_3M",
                strategy_version="1.0.0",
                manifest_path=None,
                qualification="HOLD",
                mode=bad_mode,
                allocation=bad_alloc,
            )

    # Non-QUALIFIED strategy cannot be SHADOW or ACTIVE.
    with pytest.raises(ManifestLoadError, match="STRATEGY_NOT_QUALIFIED"):
        StrategyCatalogEntry(
            strategy_id="cand_one",
            strategy_version="1.0.0",
            manifest_path=rel_ok,
            qualification="CANDIDATE",
            mode="SHADOW",
            allocation=Decimal("0"),
        )

    # Float allocation rejected.
    with pytest.raises(ManifestLoadError, match="BINARY_FLOAT_FORBIDDEN"):
        StrategyCatalogEntry(
            strategy_id=m_ok.strategy_id,
            strategy_version=m_ok.strategy_version,
            manifest_path=rel_ok,
            qualification="QUALIFIED",
            mode="ACTIVE",
            allocation=0.5,  # type: ignore[arg-type]
            spec_sha256=m_ok.spec_sha256,
            artifact_sha256=m_ok.artifact_sha256,
            governance_ceiling="ELIGIBLE_ALLOWED",
        )

    # Path traversal rejected.
    with pytest.raises(ManifestLoadError, match="UNSAFE_MANIFEST_PATH"):
        StrategyCatalogEntry(
            strategy_id=m_ok.strategy_id,
            strategy_version=m_ok.strategy_version,
            manifest_path="../escape.json",
            qualification="QUALIFIED",
            mode="INACTIVE",
            allocation=Decimal("0"),
            spec_sha256=m_ok.spec_sha256,
            artifact_sha256=m_ok.artifact_sha256,
        )

    # Duplicate IDs and sum > 1 rejected.
    e_ok = _entry_from_manifest(rel_ok, m_ok, mode="ACTIVE", allocation=Decimal("0.6"))
    e_b = _entry_from_manifest(rel_b, m_b, mode="ACTIVE", allocation=Decimal("0.5"))
    with pytest.raises(ManifestLoadError, match="DUPLICATE_STRATEGY_ID"):
        ManifestStoreDocument(catalog=(e_ok, e_ok))
    with pytest.raises(ManifestLoadError, match="ALLOCATION_BUDGET_EXCEEDED"):
        ManifestStoreDocument(catalog=(e_ok, e_b))

    # SHADOW_ONLY cannot get positive allocation.
    store.register_strategy(_entry_from_manifest(rel_sh, m_sh))
    with pytest.raises(ManifestLoadError, match="SHADOW_ONLY_BLOCKED_FROM_LAYER3"):
        store.set_allocations({m_sh.strategy_id: "0.2"})

    # Symlink manifest file rejected fail-closed.
    outside = tmp_path / "outside.json"
    outside.write_text((tmp_path / "manifests" / rel_ok).read_text(), encoding="utf-8")
    sym_dir = tmp_path / "manifests" / "sym_strat"
    sym_dir.mkdir(parents=True)
    (sym_dir / "candidate_manifest.json").symlink_to(outside)
    with pytest.raises(ManifestLoadError, match="SYMLINK_FORBIDDEN"):
        store.register_strategy(
            StrategyCatalogEntry(
                strategy_id="sym_strat",
                strategy_version="1.0.0",
                manifest_path="sym_strat/candidate_manifest.json",
                qualification="QUALIFIED",
                mode="INACTIVE",
                allocation=Decimal("0"),
                spec_sha256=m_ok.spec_sha256,
                artifact_sha256=m_ok.artifact_sha256,
            )
        )


def test_composite_rule_a_single_strategy_passthrough(tmp_path: Path) -> None:
    _, m_a, loaded_a = _write_stub_strategy(tmp_path, "strat_a", [{"BTCUSDT": "0.5"}])
    built = build_active_plugin([ActiveChildSpec(loaded=loaded_a, allocation=Decimal("1"))])
    assert built is loaded_a
    assert built.spec_sha256 == m_a.spec_sha256


def test_composite_rule_b_netting_pause_flatten_and_rule_c_stop_envelope(tmp_path: Path) -> None:
    # Child A wants +0.95 BTC, +0.95 ETH, +0.95 SOL (high gross) -> then grows BTC to +0.95 while paused!
    # Child B wants -0.55 BTC, +0.95 ETH, +0.95 SOL (opposite BTC nets cleanly; ETH/SOL exceed 1.85 -> scaled down!)
    stop_a = CatastropheStopSpecV2(
        floor_pct=Decimal("0.30"),
        atr_24h_mult=Decimal("5"),
        max_distance_pct=Decimal("0.35"),
        liquidation_safety_fraction=Decimal("0.70"),
    )
    stop_b = CatastropheStopSpecV2(
        floor_pct=Decimal("0.20"),
        atr_24h_mult=Decimal("3"),
        max_distance_pct=Decimal("0.25"),
        liquidation_safety_fraction=Decimal("0.60"),
    )
    _, _, loaded_a = _write_stub_strategy(
        tmp_path,
        "strat_a",
        [
            {"BTCUSDT": "0.80", "ETHUSDT": "0.60", "SOLUSDT": "0.40"},
            {"BTCUSDT": "0.95", "ETHUSDT": "0.40", "SOLUSDT": "0.0"},
            {"BTCUSDT": "-0.50", "ETHUSDT": "0.20", "SOLUSDT": "0.50"},
        ],
        catastrophe_stop=stop_a,
    )
    _, _, loaded_b = _write_stub_strategy(
        tmp_path,
        "strat_b",
        [
            {"BTCUSDT": "-0.50", "ETHUSDT": "0.60", "SOLUSDT": "0.70"},
            {"BTCUSDT": "-0.50", "ETHUSDT": "0.60", "SOLUSDT": "0.70"},
            {"BTCUSDT": "-0.50", "ETHUSDT": "0.60", "SOLUSDT": "0.70"},
        ],
        catastrophe_stop=stop_b,
    )

    built = build_active_plugin(
        [
            ActiveChildSpec(loaded=loaded_a, allocation=Decimal("0.5")),
            ActiveChildSpec(loaded=loaded_b, allocation=Decimal("0.5")),
        ]
    )
    assert built is not None
    assert built.strategy_id == COMPOSITE_STRATEGY_ID
    plugin = built.plugin
    assert isinstance(plugin, CompositePortfolioPlugin)

    # Rule C: strictest (min) catastrophe stop envelope across children.
    cs = plugin.manifest_v2.catastrophe_stop
    assert cs.floor_pct == Decimal("0.20")
    assert cs.atr_24h_mult == Decimal("3")
    assert cs.max_distance_pct == Decimal("0.25")
    assert cs.liquidation_safety_fraction == Decimal("0.60")

    # Cycle 0: opposite-sign BTC nets (0.40 - 0.25 = +0.15), gross capped <= 1.85!
    st0 = plugin.initial_state(BASE_MS)
    dec0 = plugin.evaluate_portfolio_v2(_make_frame(0), state=st0, equity_usdt=Decimal("1000"))
    assert dec0.catastrophe_stops == {}
    assert dec0.gross_leverage <= DEFAULT_MAX_GROSS_LEVERAGE
    assert dec0.target_weights["BTCUSDT"] == Decimal("0.15")
    # Child equity isolation check: each child received 1000 * 0.5 = 500
    assert json.loads(dec0.next_state.payload["child_states"]["strat_a"])["payload"]["last_eq"] == "500.0"

    # Pause child A: strict contraction-only (no expansion, no flip, 0 stays 0).
    plugin.set_child_mode("strat_a", "PAUSE_NEW_ENTRIES")
    dec1 = plugin.evaluate_portfolio_v2(_make_frame(1), state=dec0.next_state)
    # Child A had BTC=+0.40, raw=+0.475 -> clamped to +0.40; B=-0.25 -> net=+0.15.
    # Child A had ETH=+0.30, raw=+0.20 -> contracted to +0.20.
    vw_a1 = dec1.diagnostics["virtual_weights"]["strat_a"]
    assert Decimal(vw_a1["BTCUSDT"]) == Decimal("0.40")
    assert Decimal(vw_a1["ETHUSDT"]) == Decimal("0.20")
    assert "SOLUSDT" not in vw_a1  # zeroed

    # Cycle 2: Child A tries to flip BTC (-0.25) and re-enter SOL (+0.25) while paused -> blocked!
    dec2 = plugin.evaluate_portfolio_v2(_make_frame(2), state=dec1.next_state)
    vw_a2 = dec2.diagnostics["virtual_weights"]["strat_a"]
    assert "BTCUSDT" not in vw_a2  # flip clamped to 0
    assert "SOLUSDT" not in vw_a2  # new entry from 0 blocked
    assert Decimal(vw_a2["ETHUSDT"]) == Decimal("0.10")  # contracted further 0.20 -> 0.10

    # Flatten child A only: child B's virtual weights stay untouched!
    flat_dec = plugin.build_flatten_child_decision(
        dec2.next_state, strategy_id="strat_a", decision_ms=BASE_MS + 4 * HOUR_MS
    )
    assert flat_dec.catastrophe_stops == {}
    assert flat_dec.target_weights["BTCUSDT"] == Decimal("-0.25")
    assert flat_dec.target_weights["ETHUSDT"] == Decimal("0.30")
    assert flat_dec.target_weights["SOLUSDT"] == Decimal("0.35")
    assert plugin.get_child_modes(flat_dec.next_state)["strat_a"] == "PAUSE_NEW_ENTRIES"
    assert plugin.get_child_modes(flat_dec.next_state)["strat_b"] == "ACTIVE"

    # Also test downward proportional gross-cap scaling directly.
    from quant_core.plugins.composite import _net_and_cap_weights

    net_scaled, vw_scaled = _net_and_cap_weights(
        {
            "strat_a": {"BTCUSDT": Decimal("0.90"), "ETHUSDT": Decimal("0.90"), "SOLUSDT": Decimal("0.60")},
            "strat_b": {"BTCUSDT": Decimal("0.00"), "ETHUSDT": Decimal("0.00"), "SOLUSDT": Decimal("0.00")},
        },
        symbols=SYMBOLS,
        max_leg_leverage=Decimal("0.95"),
        max_gross_leverage=Decimal("1.85"),
        weight_quant=Decimal("0.000001"),
    )
    assert sum((abs(w) for w in net_scaled.values()), Decimal("0")) <= Decimal("1.85")
    assert sum((abs(w) for w in vw_scaled["strat_a"].values()), Decimal("0")) <= Decimal("1.85")

    # End-to-end PortfolioRebalancer integration (Rule C single-sided net stops + restart zero-drift).
    reb = PortfolioRebalancer(built, initial_cash=Decimal("5000"), start_ms=BASE_MS)
    cyc0 = reb.run_cycle(_make_frame(0))
    assert cyc0.uncovered_protection_qty == Decimal("0")
    assert cyc0.gross_leverage_after <= DEFAULT_MAX_GROSS_LEVERAGE
    ckpt = reb.checkpoint()

    reb_restored = PortfolioRebalancer(built, initial_cash=Decimal("5000"), start_ms=BASE_MS)
    reb_restored.restore(ckpt)
    assert reb_restored.state.state_sha256 == reb.state.state_sha256  # type: ignore[union-attr]
    # Verify exact deterministic continuation across StrategyStateV2 JSON round-trip.
    state_json = dec0.next_state.to_json()
    reloaded_st = StrategyStateV2.from_json(state_json, expected_sha256=dec0.next_state.state_sha256)
    cont_a = plugin.evaluate_portfolio_v2(_make_frame(1), state=dec0.next_state)
    cont_b = plugin.evaluate_portfolio_v2(_make_frame(1), state=reloaded_st)
    assert cont_a.decision_sha256 == cont_b.decision_sha256


def test_load_registry_from_catalog_uses_composite_and_shadow(tmp_path: Path) -> None:
    rel_a, m_a, _ = _write_stub_strategy(tmp_path, "strat_a", [{"BTCUSDT": "0.6"}])
    rel_b, m_b, _ = _write_stub_strategy(tmp_path, "strat_b", [{"BTCUSDT": "-0.4"}])
    rel_c, m_c, _ = _write_stub_strategy(
        tmp_path, "strat_shadow", [{"ETHUSDT": "0.2"}], governance_ceiling="SHADOW_ONLY"
    )
    store = ManifestStore(tmp_path)
    store.register_strategy(_entry_from_manifest(rel_a, m_a))
    store.register_strategy(_entry_from_manifest(rel_b, m_b))
    store.register_strategy(_entry_from_manifest(rel_c, m_c))
    store.set_mode("strat_shadow", "SHADOW")
    store.set_allocations({"strat_a": "0.5", "strat_b": "0.5"})

    reg = ManifestLoader().load_registry(store.config_path)
    assert reg.primary is not None
    assert reg.primary.strategy_id == COMPOSITE_STRATEGY_ID
    assert [s.strategy_id for s in reg.shadow] == ["strat_shadow"]
    assert reg.metadata["reload_required"] is True
    assert reg.metadata["active_config_version"] == 1
    assert len(reg.metadata["active_children"]) == 2


def test_composite_preserves_offsetting_virtual_weights_and_pure_flatten_decision(
    tmp_path: Path,
) -> None:
    """Exact +0.50/-0.50 offset must not erase virtual weights, and build_flatten stays pure."""
    rel_a, _m_a, _ = _write_stub_strategy(
        tmp_path, "strat_a", [{"BTCUSDT": "0.8"}, {"BTCUSDT": "0.8"}]
    )
    rel_b, _m_b, _ = _write_stub_strategy(
        tmp_path, "strat_b", [{"BTCUSDT": "-0.8"}, {"BTCUSDT": "-0.8"}]
    )
    loader = ManifestLoader()
    la = loader.load(tmp_path / "manifests" / rel_a)
    lb = loader.load(tmp_path / "manifests" / rel_b)
    built = build_active_plugin(
        [
            ActiveChildSpec(loaded=la, allocation=Decimal("0.5"), mode="ACTIVE"),
            ActiveChildSpec(loaded=lb, allocation=Decimal("0.5"), mode="ACTIVE"),
        ]
    )
    assert built is not None
    plugin = built.plugin
    assert isinstance(plugin, CompositePortfolioPlugin)

    dec0 = plugin.evaluate_portfolio_v2(_make_frame(0), state=plugin.initial_state(BASE_MS))
    # Net BTCUSDT is 0, but both virtual sub-portfolios retain +0.4 / -0.4!
    assert dec0.target_weights["BTCUSDT"] == Decimal("0")
    assert dec0.next_state is not None
    assert Decimal(dec0.next_state.payload["virtual_weights"]["strat_a"]["BTCUSDT"]) == Decimal("0.4")
    assert Decimal(dec0.next_state.payload["virtual_weights"]["strat_b"]["BTCUSDT"]) == Decimal("-0.4")

    # Pausing strat_a must hold its +0.5 virtual long rather than dropping to 0 and flipping net to -0.5.
    plugin.set_child_mode("strat_a", "PAUSE_NEW_ENTRIES")
    dec1 = plugin.evaluate_portfolio_v2(_make_frame(1), state=dec0.next_state)
    assert dec1.target_weights["BTCUSDT"] == Decimal("0")

    # build_flatten_child_decision must be pure (not mutate plugin._mode_overrides before commit).
    plugin.set_child_mode("strat_a", "ACTIVE")
    _ = plugin.build_flatten_child_decision(
        dec1.next_state, strategy_id="strat_a", decision_ms=BASE_MS + 3 * HOUR_MS
    )
    assert plugin.get_child_modes()["strat_a"] == "ACTIVE"


@pytest.mark.parametrize("mode", ["SHADOW", "INACTIVE"])
def test_stale_toggle_cannot_erase_active_allocation(tmp_path: Path, mode: str) -> None:
    rel, manifest, _ = _write_stub_strategy(tmp_path, "strat_a", [{"BTCUSDT": "0.3"}])
    store = ManifestStore(tmp_path)
    store.register_strategy(_entry_from_manifest(rel, manifest))
    committed = store.set_allocations({"strat_a": "1"})
    with pytest.raises(ManifestLoadError, match="ACTIVE_STRATEGY_REQUIRES_ALLOCATIONS_OR_FLATTEN"):
        store.set_mode("strat_a", mode)
    assert store.load() == committed
