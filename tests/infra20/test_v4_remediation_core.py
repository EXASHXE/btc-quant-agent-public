"""Comprehensive regression tests for AGY-B Wave 3-R1 Track 2 Core Remediation (F1, F3, F4, F5, F6, F7, F10)."""

from __future__ import annotations

import dataclasses
import json
from decimal import Decimal
from pathlib import Path

import pytest

from quant_core.execution_kernel import (
    BTCUSDT_MIN_NOTIONAL_100_FIXTURE,
    NS_PER_MS,
    PINNED_PROXY_TERMINAL_FILTERS,
    ZERO,
    AccountState,
    EffectiveFilterSpec,
    IntentKind,
    OrderState,
    SinkOrderRequest,
)
from quant_core.manifest_loader import (
    ACTIVE_MANIFESTS_SCHEMA,
    ManifestLoader,
    ManifestLoadError,
    compute_file_sha256,
)
from quant_core.manifest_loader import (
    HOLD_STRATEGY_IDS as LOADER_HOLD_STRATEGY_IDS,
)
from quant_core.portfolio_rebalancer import (
    FlattenResult,
    PortfolioRebalancer,
    SimulatedTakerVenue,
    VenueOrderResult,
)
from quant_core.portfolio_v2 import (
    HOLD_STRATEGY_IDS,
    CandidateManifestV2,
    CatastropheStopSpecV2,
    ExecutionProfileSpecV2,
    HourlyFeatureBarV2,
    PortfolioTargetDecisionV2,
    S2SeriesPointV2,
    S2SnapshotV2,
)
from quant_core.strategy_contracts import HOUR_MS, StrategyContractError
from quant_core.strategy_v2 import CrossAssetFrameV2

BASE_MS = 1_644_966_000_000  # 2022-02-15T23:00:00Z (Astra Feb 14-15, 2022 SOL witness end)
GEN_SHA = "1" * 64
PUB_SHA = "2" * 64

_MOCK_PLUGIN_SOURCE = '''"""Deterministic mock ABI-V4 PortfolioPluginV2 for remediation tests."""
from __future__ import annotations
from quant_core.portfolio_v2 import (
    PORTFOLIO_STATE_SYMBOL,
    CandidateManifestV2,
    PortfolioTargetDecisionV2,
    quantize_portfolio_weights_down,
)
from quant_core.strategy_v2 import StrategyStateV2


class PortfolioPlugin:
    def __init__(self, manifest: CandidateManifestV2) -> None:
        self._manifest = manifest

    @property
    def manifest_v2(self) -> CandidateManifestV2:
        return self._manifest

    def initial_state(self, cycle_ms: int) -> StrategyStateV2:
        return StrategyStateV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            symbol=PORTFOLIO_STATE_SYMBOL,
            state_version=1,
            updated_ms=cycle_ms,
            payload={"bars_seen": 0},
        )

    def evaluate_portfolio_v2(
        self, frame, *, state=None, positions=None, equity_usdt=None, filter_specs=None
    ) -> PortfolioTargetDecisionV2:
        del positions, equity_usdt, filter_specs
        st = state or self.initial_state(frame.cycle_ms)
        bars_seen = int(st.payload.get("bars_seen", 0)) + 1
        schedule = self._manifest.parameters.get("schedule")
        if schedule and bars_seen <= len(schedule):
            raw_weights = dict(schedule[bars_seen - 1])
        else:
            raw_weights = dict(self._manifest.parameters.get("weights", {}))
        clean_weights = quantize_portfolio_weights_down(
            raw_weights,
            max_leg_leverage=self._manifest.execution_profile.max_leg_leverage,
            max_gross_leverage=self._manifest.execution_profile.max_gross_leverage,
        )
        next_st = st.with_payload({"bars_seen": bars_seen}, updated_ms=frame.cycle_ms)
        return PortfolioTargetDecisionV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            decision_ms=frame.bar_cutoff_ms,
            target_weights=clean_weights,
            max_gross_leverage=self._manifest.execution_profile.max_gross_leverage,
            max_leg_leverage=self._manifest.execution_profile.max_leg_leverage,
            next_state=next_st,
        )
'''


def _write_strategy(
    directory: Path,
    *,
    strategy_id: str,
    plugin_filename: str = "candidate.py",
    weights: dict[str, str] | None = None,
    schedule: list[dict[str, str]] | None = None,
    symbols: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "SOLUSDT"),
    execution_profile: ExecutionProfileSpecV2 | None = None,
    catastrophe_stop: CatastropheStopSpecV2 | None = None,
    governance_ceiling: str = "SHADOW_ONLY",
    data_pins: dict[str, str] | None = None,
    s2_max_staleness_ms: int = 120 * HOUR_MS,
    plugin_source: str = _MOCK_PLUGIN_SOURCE,
) -> tuple[Path, Path, CandidateManifestV2]:
    directory.mkdir(parents=True, exist_ok=True)
    plugin_path = directory / plugin_filename
    plugin_path.write_text(plugin_source, encoding="utf-8")
    art_sha = compute_file_sha256(plugin_path)
    params: dict[str, object] = {}
    if weights is not None:
        params["weights"] = weights
    if schedule is not None:
        params["schedule"] = schedule
    manifest = CandidateManifestV2.build(
        strategy_id=strategy_id,
        strategy_version="1.0.0",
        plugin_module=plugin_filename,
        plugin_class="PortfolioPlugin",
        symbols=symbols,
        warmup_bars={"1h": 24},
        parameters=params,
        execution_profile=execution_profile or ExecutionProfileSpecV2(),
        catastrophe_stop=catastrophe_stop or CatastropheStopSpecV2(),
        governance_ceiling=governance_ceiling,
        s2_max_staleness_ms=s2_max_staleness_ms,
        data_pins=data_pins or {},
        artifact_sha256=art_sha,
    )
    manifest_path = directory / f"{strategy_id.lower()}_manifest.json"
    manifest_path.write_text(manifest.to_json(), encoding="utf-8")
    return manifest_path, plugin_path, manifest


def _make_frame(t_ms: int, marks: dict[str, Decimal]) -> CrossAssetFrameV2:
    bars = {}
    avail = {}
    for sym, px in sorted(marks.items()):
        bar = HourlyFeatureBarV2(
            open_ms=t_ms - HOUR_MS,
            end_ms=t_ms,
            open=px,
            high=px * Decimal("1.01"),
            low=px * Decimal("0.99"),
            close=px,
            volume=Decimal("1000"),
            taker_buy_volume=Decimal("500"),
        )
        bars[sym] = {"1h": (bar,)}
        avail[sym] = {"1h": True}
    return CrossAssetFrameV2(
        generation_id=GEN_SHA,
        cycle_ms=t_ms,
        bar_cutoff_ms=t_ms,
        symbols=tuple(sorted(marks.keys())),
        evidence_lane="DEV",
        source_origin="REMEDIATION_TEST",
        source_publication_sha256=PUB_SHA,
        bars=bars,
        availability_mask=avail,
    )


def _filters(symbol: str, ts_ms: int) -> EffectiveFilterSpec | None:
    del ts_ms
    if symbol == "BTCUSDT":
        return BTCUSDT_MIN_NOTIONAL_100_FIXTURE
    return PINNED_PROXY_TERMINAL_FILTERS.get(symbol)


class _FaultInjectionVenue(SimulatedTakerVenue):
    """Configurable fault-injection venue reproducing Astra F4 & F5 witnesses."""

    def __init__(self, *, initial_cash: Decimal, impact_bps: Decimal = ZERO) -> None:
        super().__init__(initial_cash=initial_cash, impact_bps=impact_bps)
        self.reject_stops: bool = False
        self.reject_emergency_reduce: bool = False
        self.refuse_stop_cancel: bool = False
        self.partial_exit_fraction: Decimal | None = None

    def submit_order(
        self,
        request: SinkOrderRequest,
        *,
        ref_px: Decimal,
        filter_spec: EffectiveFilterSpec,
        now_ms: int,
    ) -> VenueOrderResult:
        if request.intent_kind == IntentKind.PROTECTIVE_STOP and self.reject_stops:
            return VenueOrderResult(
                accepted=False,
                order_state=OrderState.REJECTED,
                reject_reason="INJECTED_STOP_REJECT",
            )
        if request.intent_kind == IntentKind.EMERGENCY_REDUCE and self.reject_emergency_reduce:
            return VenueOrderResult(
                accepted=False,
                order_state=OrderState.REJECTED,
                reject_reason="INJECTED_EMERGENCY_REDUCE_REJECT",
            )
        if (
            request.intent_kind in (IntentKind.EXIT, IntentKind.FLATTEN)
            and self.partial_exit_fraction is not None
        ):
            half_req = dataclasses.replace(request, qty=request.qty * self.partial_exit_fraction)
            res = super().submit_order(
                half_req,
                ref_px=ref_px,
                filter_spec=filter_spec,
                now_ms=now_ms,
            )
            return dataclasses.replace(res, order_state=OrderState.ACKNOWLEDGED)
        return super().submit_order(
            request,
            ref_px=ref_px,
            filter_spec=filter_spec,
            now_ms=now_ms,
        )

    def cancel_order(
        self,
        client_order_id: str,
        *,
        symbol: str,
        is_algo: bool,
        now_ms: int,
    ) -> bool:
        if is_algo and self.refuse_stop_cancel:
            return False
        return super().cancel_order(
            client_order_id, symbol=symbol, is_algo=is_algo, now_ms=now_ms
        )


# ---------------------------------------------------------------------------
# F1: Catastrophe Stop Non-Ratcheting Policy & Stop-Trigger Fill Replay
# ---------------------------------------------------------------------------


def test_f1_catastrophe_stop_spec_defaults_are_35pct_non_ratcheting() -> None:
    spec = CatastropheStopSpecV2()
    assert spec.floor_pct == Decimal("0.35")
    assert spec.atr_24h_mult == Decimal("5")
    assert spec.max_distance_pct == Decimal("0.35")
    assert spec.liquidation_safety_fraction == Decimal("0.70")

    from_empty = CatastropheStopSpecV2.from_mapping({})
    assert from_empty == spec


def test_f1_feb_2022_sol_witness_retains_entry_stop_without_ratcheting_zero_crossings(
    tmp_path: Path,
) -> None:
    """Astra Feb 14-15, 2022 SOL witness: 0 stop crossings and no hourly ratcheting."""
    stop_spec = CatastropheStopSpecV2(
        floor_pct=Decimal("0.35"),
        atr_24h_mult=Decimal("5"),
        max_distance_pct=Decimal("0.35"),
        liquidation_safety_fraction=Decimal("0.70"),
    )
    m_path, _, _ = _write_strategy(
        tmp_path / "f1_sol",
        strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
        symbols=("SOLUSDT",),
        weights={"SOLUSDT": "-0.10"},
        execution_profile=ExecutionProfileSpecV2(
            deadband_abs=Decimal("0.05"),
            deadband_rel=Decimal("0.20"),
        ),
        catastrophe_stop=stop_spec,
    )
    loaded = ManifestLoader().load(m_path)
    begin_ms = BASE_MS - 72 * HOUR_MS
    reb = PortfolioRebalancer(
        loaded,
        initial_cash=Decimal("5000"),
        filter_resolver=_filters,
        start_ms=begin_ms - HOUR_MS,
        impact_bps=ZERO,
    )

    # Simulate SOL short opening around $95.00, dipping to $91.08 on Feb 14 (where old ratcheting
    # tightened stop to $104.75), then rebounding to $102.55 on Feb 15 23:00 UTC with 5m perp high
    # $104.77, 5m mark high $105.27, and hourly high $105.77.
    sol_path = [
        Decimal("95.00"),
        Decimal("93.50"),
        Decimal("91.08"),  # Feb 14 trough that previously ratcheted stop to 104.75!
        Decimal("92.40"),
        Decimal("96.80"),
        Decimal("100.10"),
        Decimal("102.55"),  # Feb 15 23:00 UTC
    ]
    initial_stop_px: Decimal | None = None
    for idx, px in enumerate(sol_path):
        t = begin_ms + idx * HOUR_MS
        res = reb.run_cycle(_make_frame(t, {"SOLUSDT": px}))
        assert res.uncovered_protection_qty == ZERO
        cur_stop = reb._active_stop_px["SOLUSDT"]
        if idx == 0:
            initial_stop_px = cur_stop
            # Anchored at entry 95.00 * 1.35 = 128.25 (tick-quantized adversely)
            assert initial_stop_px == Decimal("128.25")
            assert reb._avg_entry_px["SOLUSDT"] == Decimal("95.00")
        else:
            # Confirmed entry stop MUST be retained untouched — zero hourly ratcheting!
            assert cur_stop == initial_stop_px
            assert res.protective_stop_actions[-1].action == "RETAINED"

    # Replay Astra's exact Feb 15 23:35-23:55 5m perp & mark extrema -> ZERO stop crossings!
    fills_5m_perp = reb.check_stop_triggers(
        {"SOLUSDT": {"perp_low": Decimal("102.10"), "perp_high": Decimal("104.77")}},
        now_ms=BASE_MS + 35 * 60_000,
    )
    fills_5m_mark = reb.check_stop_triggers(
        {"SOLUSDT": {"mark_low": Decimal("102.20"), "mark_high": Decimal("105.27")}},
        now_ms=BASE_MS + 40 * 60_000,
    )
    fills_1h_high = reb.check_stop_triggers(
        {"SOLUSDT": (Decimal("102.00"), Decimal("105.77"))},
        now_ms=BASE_MS + 55 * 60_000,
    )
    assert fills_5m_perp == ()
    assert fills_5m_mark == ()
    assert fills_1h_high == ()
    assert reb.engine.positions["SOLUSDT"] < ZERO
    assert reb._active_stop_px["SOLUSDT"] == initial_stop_px


def test_f1_resize_preserves_stop_tracks_weighted_avg_entry_and_enforces_liq_cap(
    tmp_path: Path,
) -> None:
    """Same-direction ADD/REDUCE preserve existing stop without ratcheting & tighten only on liq-safety cap."""
    m_path, _, manifest = _write_strategy(
        tmp_path / "f1_resize",
        strategy_id="F1_RESIZE_POLICY",
        symbols=("ETHUSDT",),
        execution_profile=ExecutionProfileSpecV2(deadband_abs=ZERO, deadband_rel=ZERO),
        catastrophe_stop=CatastropheStopSpecV2(
            floor_pct=Decimal("0.35"),
            atr_24h_mult=Decimal("0"),
            max_distance_pct=Decimal("0.35"),
            liquidation_safety_fraction=Decimal("0.70"),
        ),
    )
    reb = PortfolioRebalancer(
        ManifestLoader().load(m_path),
        initial_cash=Decimal("10000"),
        filter_resolver=_filters,
        start_ms=BASE_MS - HOUR_MS,
        impact_bps=ZERO,
    )

    # Open 2.0 ETH LONG at $2,000 -> stop = $1,300 (-35%), avg_entry = $2,000.
    dec1 = PortfolioTargetDecisionV2(
        manifest.strategy_id, manifest.strategy_version, manifest.spec_sha256, BASE_MS, {"ETHUSDT": Decimal("0.40")}
    )
    r1 = reb.rebalance_decision(dec1, marks={"ETHUSDT": Decimal("2000")})
    assert r1.positions_after["ETHUSDT"] == Decimal("2")
    assert reb._avg_entry_px["ETHUSDT"] == Decimal("2000")
    assert reb._active_stop_px["ETHUSDT"] == Decimal("1300")

    # Price rallies to $2,400 and ADD +1.0 ETH (target weight ~0.68 -> 3.0 ETH total).
    # Weighted avg entry = (2 * 2000 + 1 * 2400) / 3 = 2133.3333...
    # Cap stop = 2133.3333 * 0.65 = 1386.6666 > 1300 -> violates weighted-average-entry cap -> tightens strictly to cap_stop!
    dec2 = PortfolioTargetDecisionV2(
        manifest.strategy_id,
        manifest.strategy_version,
        manifest.spec_sha256,
        BASE_MS + HOUR_MS,
        {"ETHUSDT": Decimal("0.68")},
    )
    r2 = reb.rebalance_decision(dec2, marks={"ETHUSDT": Decimal("2400")})
    assert r2.positions_after["ETHUSDT"] > Decimal("2")
    assert reb._avg_entry_px["ETHUSDT"] > Decimal("2000")
    assert reb._active_stop_px["ETHUSDT"] > Decimal("1300")
    assert r2.uncovered_protection_qty == ZERO

    # Save & restore checkpoint -> _avg_entry_px is preserved across restart!
    saved_avg = reb._avg_entry_px["ETHUSDT"]
    saved_stop = reb._active_stop_px["ETHUSDT"]
    assert Decimal(reb.checkpoint()["avg_entry_px"]["ETHUSDT"]) == saved_avg

    # Same-direction REDUCE preserves weighted-average entry price AND preserves existing_stop without ratcheting!
    dec3 = PortfolioTargetDecisionV2(
        manifest.strategy_id,
        manifest.strategy_version,
        manifest.spec_sha256,
        BASE_MS + 2 * HOUR_MS,
        {"ETHUSDT": Decimal("0.30")},
    )
    r3 = reb.rebalance_decision(dec3, marks={"ETHUSDT": Decimal("2600")})
    assert r3.positions_after["ETHUSDT"] < r2.positions_after["ETHUSDT"]
    assert reb._avg_entry_px["ETHUSDT"] == saved_avg
    assert reb._active_stop_px["ETHUSDT"] == saved_stop
    assert r3.uncovered_protection_qty == ZERO


def test_f1_adversarial_spike_beyond_confirmed_stop_fires_trigger_fill_and_flattens(
    tmp_path: Path,
) -> None:
    m_path, _, _ = _write_strategy(
        tmp_path / "f1_spike",
        strategy_id="SP2_BALANCED_RB5_R1B_3M",
        symbols=("SOLUSDT",),
        weights={"SOLUSDT": "-0.40"},
        catastrophe_stop=CatastropheStopSpecV2(
            floor_pct=Decimal("0.35"),
            atr_24h_mult=Decimal("5"),
            max_distance_pct=Decimal("0.35"),
            liquidation_safety_fraction=Decimal("0.70"),
        ),
    )
    reb = PortfolioRebalancer(
        ManifestLoader().load(m_path),
        initial_cash=Decimal("5000"),
        filter_resolver=_filters,
        start_ms=BASE_MS - HOUR_MS,
        impact_bps=Decimal("2"),
    )
    r1 = reb.run_cycle(_make_frame(BASE_MS, {"SOLUSDT": Decimal("100")}))
    assert r1.positions_after["SOLUSDT"] < ZERO
    stop_cid = reb._active_stop_order_id("SOLUSDT")
    assert stop_cid is not None
    stop_px = reb._active_stop_px["SOLUSDT"]
    # Entry fill with 2 bps impact is 99.98 -> 99.98 * 1.35 = 134.973 -> tick-quantized 134.98.
    assert stop_px == Decimal("134.98")

    # Adversarial 5m bar spikes past confirmed short stop ($135 -> high $140).
    triggered = reb.check_stop_triggers(
        {"SOLUSDT": {"low": Decimal("101"), "high": Decimal("140")}},
        now_ms=BASE_MS + 5 * 60_000,
    )
    assert len(triggered) == 1
    assert triggered[0].client_order_id == stop_cid
    assert triggered[0].symbol == "SOLUSDT"
    assert triggered[0].side == 1
    assert reb.engine.positions.get("SOLUSDT", ZERO) == ZERO
    assert reb.engine.total_uncovered_protection_qty() == ZERO
    assert "SOLUSDT" not in reb._active_stop_px
    assert "SOLUSDT" not in reb._avg_entry_px
    assert isinstance(reb.venue, SimulatedTakerVenue)
    assert reb.venue.positions == {}
    assert reb.venue.open_orders == {}
    assert reb.engine.verify_ledger_conservation(now_ns=(BASE_MS + 6 * 60_000) * NS_PER_MS)


# ---------------------------------------------------------------------------
# F3: HOLD Denylist, Approved Roots, Registry Keys, Full Equality
# ---------------------------------------------------------------------------


def test_f3_hold_strategy_ids_rejected_before_artifact_touch(tmp_path: Path) -> None:
    assert HOLD_STRATEGY_IDS == frozenset({"SP2_ALPHA_SC4_R1B_3M", "SP2_ALPHA_SC4"})
    assert LOADER_HOLD_STRATEGY_IDS == HOLD_STRATEGY_IDS

    sentinel = tmp_path / "hold_exec_sentinel.txt"
    sentinel_source = (
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('RAN', encoding='utf-8')\n"
        + _MOCK_PLUGIN_SOURCE
    )
    loader = ManifestLoader()
    for hold_id in sorted(HOLD_STRATEGY_IDS):
        m_path, _, manifest = _write_strategy(
            tmp_path / hold_id,
            strategy_id=hold_id,
            weights={"BTCUSDT": "0.20"},
            plugin_source=sentinel_source,
        )
        with pytest.raises(ManifestLoadError, match="STRATEGY_ON_HOLD"):
            loader.load_manifest(m_path)
        with pytest.raises(ManifestLoadError, match="STRATEGY_ON_HOLD"):
            loader.load_manifest(manifest)
        with pytest.raises(ManifestLoadError, match="STRATEGY_ON_HOLD"):
            loader.load(m_path)
        assert not sentinel.exists()


def test_f3_unapproved_artifact_roots_and_path_traversal_rejected(tmp_path: Path) -> None:
    approved_dir = tmp_path / "approved"
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(parents=True)
    outside_plugin = outside_dir / "outside_plugin.py"
    outside_plugin.write_text(_MOCK_PLUGIN_SOURCE, encoding="utf-8")
    outside_sha = compute_file_sha256(outside_plugin)

    m_path, _, manifest = _write_strategy(
        approved_dir,
        strategy_id="ROOT_GUARD_TEST",
        weights={"ETHUSDT": "0.20"},
    )
    loader = ManifestLoader()

    # Path traversal via '..' rejected.
    with pytest.raises(ManifestLoadError, match="UNAPPROVED_ARTIFACT_ROOT"):
        loader.load(m_path, plugin_path="../outside/outside_plugin.py")

    # Absolute path outside manifest directory rejected when not in allowed_artifact_roots.
    outside_manifest = CandidateManifestV2.build(
        strategy_id="ROOT_GUARD_OUTSIDE",
        strategy_version="1.0.0",
        plugin_module="outside_plugin.py",
        symbols=("ETHUSDT",),
        warmup_bars={"1h": 24},
        parameters={"weights": {"ETHUSDT": "0.20"}},
        artifact_sha256=outside_sha,
    )
    outside_m_path = approved_dir / "outside_ref.json"
    outside_m_path.write_text(outside_manifest.to_json(), encoding="utf-8")
    with pytest.raises(ManifestLoadError, match="UNAPPROVED_ARTIFACT_ROOT"):
        loader.load(outside_m_path, plugin_path=outside_plugin)

    # Symlink escaping approved directory rejected.
    symlink_plugin = approved_dir / "escape_link.py"
    symlink_plugin.symlink_to(outside_plugin)
    symlink_manifest = CandidateManifestV2.build(
        strategy_id="ROOT_GUARD_SYMLINK",
        strategy_version="1.0.0",
        plugin_module="escape_link.py",
        symbols=("ETHUSDT",),
        warmup_bars={"1h": 24},
        parameters={"weights": {"ETHUSDT": "0.20"}},
        artifact_sha256=outside_sha,
    )
    symlink_m_path = approved_dir / "symlink_ref.json"
    symlink_m_path.write_text(symlink_manifest.to_json(), encoding="utf-8")
    with pytest.raises(ManifestLoadError, match="UNAPPROVED_ARTIFACT_ROOT"):
        loader.load(symlink_m_path)

    # Untrusted dotted module on sys.path (e.g., stdlib 'os') rejected.
    os_mod_manifest = CandidateManifestV2.build(
        strategy_id="ROOT_GUARD_STDLIB_ESCAPE",
        strategy_version="1.0.0",
        plugin_module="os",
        symbols=("ETHUSDT",),
        warmup_bars={"1h": 24},
        parameters={},
        artifact_sha256=outside_sha,
    )
    with pytest.raises(ManifestLoadError, match="UNAPPROVED_ARTIFACT_ROOT"):
        loader.load(os_mod_manifest)

    # Explicitly approving outside_dir allows verified load.
    explicit_loader = ManifestLoader(allowed_artifact_roots=(outside_dir,))
    loaded = explicit_loader.load(outside_m_path, plugin_path=outside_plugin)
    assert loaded.artifact_path == outside_plugin.resolve()
    assert manifest.strategy_id == "ROOT_GUARD_TEST"


def test_f3_registry_conflicting_keys_duplicates_and_active_strategy_id(tmp_path: Path) -> None:
    m1_path, _, _ = _write_strategy(tmp_path / "s1", strategy_id="STRAT_ONE", weights={"ETHUSDT": "0.2"})
    m2_path, _, _ = _write_strategy(tmp_path / "s2", strategy_id="STRAT_TWO", weights={"ETHUSDT": "-0.2"})
    loader = ManifestLoader()

    # Conflicting map key != manifest.strategy_id.
    with pytest.raises(ManifestLoadError, match="REGISTRY_KEY_MISMATCH"):
        loader.load_registry(
            {
                "schema_version": ACTIVE_MANIFESTS_SCHEMA,
                "shadow_manifests": {"WRONG_KEY": str(m1_path)},
            }
        )

    # Conflicting entry declared strategy_id != manifest.strategy_id.
    with pytest.raises(ManifestLoadError, match="REGISTRY_KEY_MISMATCH"):
        loader.load_registry(
            {
                "schema_version": ACTIVE_MANIFESTS_SCHEMA,
                "shadow_manifests": [{"strategy_id": "WRONG_KEY", "manifest_path": str(m1_path)}],
            }
        )

    # Duplicate strategy_id in shadow_manifests.
    with pytest.raises(ManifestLoadError, match="DUPLICATE_REGISTRY_STRATEGY_ID"):
        loader.load_registry(
            {
                "schema_version": ACTIVE_MANIFESTS_SCHEMA,
                "shadow_manifests": [str(m1_path), str(m1_path)],
            }
        )

    # Missing active_strategy_id.
    with pytest.raises(ManifestLoadError, match="ACTIVE_STRATEGY_ID_NOT_FOUND"):
        loader.load_registry(
            {
                "schema_version": ACTIVE_MANIFESTS_SCHEMA,
                "active_strategy_id": "NON_EXISTENT",
                "shadow_manifests": [str(m1_path), str(m2_path)],
            }
        )

    # active_strategy_id on HOLD.
    with pytest.raises(ManifestLoadError, match="STRATEGY_ON_HOLD"):
        loader.load_registry(
            {
                "schema_version": ACTIVE_MANIFESTS_SCHEMA,
                "active_strategy_id": "SP2_ALPHA_SC4_R1B_3M",
                "shadow_manifests": [str(m1_path)],
            }
        )


def test_f3_full_manifest_equality_and_embedded_policy_binding(tmp_path: Path) -> None:
    """Rebuilding a manifest with altered ceiling, data_pins, stop, profile, or staleness fails closed."""
    embedded_source = _MOCK_PLUGIN_SOURCE.replace(
        "from __future__ import annotations\n",
        (
            "from __future__ import annotations\n"
            'STRATEGY_ID = "BOUND_POLICY_STRAT"\n'
            'STRATEGY_VERSION = "1.0.0"\n'
            'SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")\n'
            'GOVERNANCE_CEILING = "SHADOW_ONLY"\n'
            f'DATA_PINS = {{"dev_manifest_sha256": "{GEN_SHA}"}}\n'
            f"S2_MAX_STALENESS_MS = {120 * HOUR_MS}\n"
            'CATASTROPHE_STOP = {"floor_pct": "0.35", "atr_24h_mult": "5", "max_distance_pct": "0.35", "liquidation_safety_fraction": "0.7"}\n'
            'EXECUTION_PROFILE = {"min_notional_buffer": "1.02"}\n'
        ),
        1,
    )
    m_path, p_path, orig_manifest = _write_strategy(
        tmp_path / "bound",
        strategy_id="BOUND_POLICY_STRAT",
        weights={"ETHUSDT": "0.20"},
        governance_ceiling="SHADOW_ONLY",
        data_pins={"dev_manifest_sha256": GEN_SHA},
        s2_max_staleness_ms=120 * HOUR_MS,
        execution_profile=ExecutionProfileSpecV2(min_notional_buffer=Decimal("1.02")),
        catastrophe_stop=CatastropheStopSpecV2(),
        plugin_source=embedded_source,
    )
    loader = ManifestLoader()
    loaded = loader.load(m_path)
    assert loaded.plugin.manifest_v2 == loaded.manifest

    # Keep candidate.py identical, rebuild manifest altering each policy field -> ALL rejected!
    tamper_cases = [
        {"governance_ceiling": "ELIGIBLE_ALLOWED"},
        {"data_pins": {"dev_manifest_sha256": PUB_SHA}},
        {"s2_max_staleness_ms": 121 * HOUR_MS},
        {"catastrophe_stop": CatastropheStopSpecV2(floor_pct=Decimal("0.20"))},
        {"execution_profile": ExecutionProfileSpecV2(min_notional_buffer=Decimal("1.12"))},
    ]
    for idx, patch in enumerate(tamper_cases):
        remade = CandidateManifestV2.build(
            strategy_id=orig_manifest.strategy_id,
            strategy_version=orig_manifest.strategy_version,
            plugin_module=orig_manifest.plugin_module,
            plugin_class=orig_manifest.plugin_class,
            symbols=orig_manifest.symbols,
            warmup_bars=orig_manifest.warmup_bars,
            parameters=orig_manifest.parameters,
            execution_profile=patch.get("execution_profile", orig_manifest.execution_profile),
            catastrophe_stop=patch.get("catastrophe_stop", orig_manifest.catastrophe_stop),
            governance_ceiling=patch.get("governance_ceiling", orig_manifest.governance_ceiling),
            s2_max_staleness_ms=patch.get("s2_max_staleness_ms", orig_manifest.s2_max_staleness_ms),
            data_pins=patch.get("data_pins", orig_manifest.data_pins),
            artifact_sha256=orig_manifest.artifact_sha256,
        )
        rebound_path = tmp_path / "bound" / f"rebound_{idx}.json"
        rebound_path.write_text(remade.to_json(), encoding="utf-8")
        with pytest.raises(ManifestLoadError, match="PLUGIN_MANIFEST_MISMATCH"):
            loader.load(rebound_path, plugin_path=p_path)


# ---------------------------------------------------------------------------
# F4: Eliminating Uncovered Quantity & Dual-Stop Lies on Protection Failures
# ---------------------------------------------------------------------------


def test_f4_scenario1_initial_stop_rejected_emergency_reduces_and_halts_if_reduce_fails(
    tmp_path: Path,
) -> None:
    m_path, _, manifest = _write_strategy(
        tmp_path / "f4_s1",
        strategy_id="F4_INIT_REJECT",
        symbols=("ETHUSDT", "SOLUSDT"),
        weights={"ETHUSDT": "0.20", "SOLUSDT": "0.40"},
    )
    loaded = ManifestLoader().load(m_path)

    # Case A: Venue rejects initial protective stop -> single retry fails -> EMERGENCY_REDUCE closes uncovered ETH!
    ven_a = _FaultInjectionVenue(initial_cash=Decimal("10000"), impact_bps=ZERO)
    ven_a.reject_stops = True
    reb_a = PortfolioRebalancer(
        loaded, venue=ven_a, initial_cash=Decimal("10000"), filter_resolver=_filters, start_ms=BASE_MS - HOUR_MS, impact_bps=ZERO
    )
    dec = PortfolioTargetDecisionV2(
        manifest.strategy_id,
        manifest.strategy_version,
        manifest.spec_sha256,
        BASE_MS,
        {"ETHUSDT": Decimal("0.20"), "SOLUSDT": Decimal("0.40")},
    )
    res_a = reb_a.rebalance_decision(dec, marks={"ETHUSDT": Decimal("2000"), "SOLUSDT": Decimal("100")})
    actions_a = [a.action for a in res_a.protective_stop_actions]
    assert "INITIAL_STOP_REJECTED" in actions_a
    assert "REJECTED_PRESERVED_OLD" not in actions_a
    assert "EMERGENCY_REDUCED" in actions_a
    assert any(o.phase == "EMERGENCY_REDUCE" and o.reduce_only for o in res_a.executed_orders)
    assert res_a.uncovered_protection_qty == ZERO
    assert res_a.positions_after == {}
    # Subsequent symbol SOLUSDT was refused entry after REDUCE_ONLY transition!
    assert all(o.symbol != "SOLUSDT" for o in res_a.executed_orders)

    # Case B: Venue rejects BOTH protective stops AND EMERGENCY_REDUCE -> HALTED with UNCOVERED_PROTECTION_FAULT!
    ven_b = _FaultInjectionVenue(initial_cash=Decimal("10000"), impact_bps=ZERO)
    ven_b.reject_stops = True
    ven_b.reject_emergency_reduce = True
    reb_b = PortfolioRebalancer(
        loaded, venue=ven_b, initial_cash=Decimal("10000"), filter_resolver=_filters, start_ms=BASE_MS - HOUR_MS, impact_bps=ZERO
    )
    res_b = reb_b.rebalance_decision(dec, marks={"ETHUSDT": Decimal("2000"), "SOLUSDT": Decimal("100")})
    assert res_b.account_state == AccountState.HALTED
    assert "UNCOVERED_PROTECTION_FAULT" in reb_b.engine.sticky_halt_reasons
    assert any(
        f["severity"] == "CRITICAL" and f["code"] == "UNCOVERED_PROTECTION_FAULT"
        for f in res_b.faults
    )
    assert res_b.uncovered_protection_qty > ZERO

    # Subsequent cycle refuses further entries while HALTED!
    dec2 = PortfolioTargetDecisionV2(
        manifest.strategy_id,
        manifest.strategy_version,
        manifest.spec_sha256,
        BASE_MS + HOUR_MS,
        {"ETHUSDT": Decimal("0.20"), "SOLUSDT": Decimal("0.40")},
    )
    res_b2 = reb_b.rebalance_decision(dec2, marks={"ETHUSDT": Decimal("2000"), "SOLUSDT": Decimal("100")})
    assert all(o.phase != "ENTRY" for o in res_b2.executed_orders)


def test_f4_scenario2_add_resize_stop_rejected_preserves_old_and_reduces_uncovered_delta(
    tmp_path: Path,
) -> None:
    m_path, _, manifest = _write_strategy(
        tmp_path / "f4_s2",
        strategy_id="F4_ADD_REJECT",
        symbols=("SOLUSDT",),
        execution_profile=ExecutionProfileSpecV2(deadband_abs=ZERO, deadband_rel=ZERO),
    )
    loaded = ManifestLoader().load(m_path)
    ven = _FaultInjectionVenue(initial_cash=Decimal("10000"), impact_bps=ZERO)
    reb = PortfolioRebalancer(
        loaded, venue=ven, initial_cash=Decimal("10000"), filter_resolver=_filters, start_ms=BASE_MS - HOUR_MS, impact_bps=ZERO
    )
    marks = {"SOLUSDT": Decimal("100")}

    # Cycle 1: Open 40 SOL with confirmed stop.
    dec1 = PortfolioTargetDecisionV2(
        manifest.strategy_id, manifest.strategy_version, manifest.spec_sha256, BASE_MS, {"SOLUSDT": Decimal("0.40")}
    )
    r1 = reb.rebalance_decision(dec1, marks=marks)
    assert r1.positions_after["SOLUSDT"] == Decimal("40")
    old_stop_cid = reb._active_stop_order_id("SOLUSDT")
    assert old_stop_cid is not None

    # Cycle 2: Add to 60 SOL while venue rejects replacement stop -> preserve old 40 SOL stop + EMERGENCY_REDUCE 20 SOL!
    ven.reject_stops = True
    dec2 = PortfolioTargetDecisionV2(
        manifest.strategy_id,
        manifest.strategy_version,
        manifest.spec_sha256,
        BASE_MS + HOUR_MS,
        {"SOLUSDT": Decimal("0.60")},
    )
    r2 = reb.rebalance_decision(dec2, marks=marks)
    actions = [a.action for a in r2.protective_stop_actions]
    assert "REPLACEMENT_REJECTED_OLD_INSUFFICIENT" in actions
    assert "EMERGENCY_REDUCED" in actions
    assert old_stop_cid in ven.open_orders
    assert r2.positions_after["SOLUSDT"] == Decimal("40")
    assert r2.uncovered_protection_qty == ZERO

    # Cycle 3: Shrink 40 SOL -> 20 SOL while venue rejects replacement stop ->
    # old 40 SOL stop still covers 20 SOL (uncovered == 0) -> REPLACEMENT_REJECTED_OLD_SUFFICIENT!
    dec3 = PortfolioTargetDecisionV2(
        manifest.strategy_id,
        manifest.strategy_version,
        manifest.spec_sha256,
        BASE_MS + 2 * HOUR_MS,
        {"SOLUSDT": Decimal("0.20")},
    )
    r3 = reb.rebalance_decision(dec3, marks=marks)
    assert any(a.action == "REPLACEMENT_REJECTED_OLD_SUFFICIENT" for a in r3.protective_stop_actions)
    assert Decimal("19.90") <= r3.positions_after["SOLUSDT"] <= Decimal("20")
    assert r3.uncovered_protection_qty == ZERO
    assert old_stop_cid in ven.open_orders


def test_f4_scenario3_old_stop_cancel_refused_surfaces_pending_and_reconciles_next_cycle(
    tmp_path: Path,
) -> None:
    m_path, _, manifest = _write_strategy(
        tmp_path / "f4_s3",
        strategy_id="F4_CANCEL_REFUSED",
        symbols=("SOLUSDT",),
        execution_profile=ExecutionProfileSpecV2(deadband_abs=ZERO, deadband_rel=ZERO),
    )
    loaded = ManifestLoader().load(m_path)
    ven = _FaultInjectionVenue(initial_cash=Decimal("10000"), impact_bps=ZERO)
    reb = PortfolioRebalancer(
        loaded, venue=ven, initial_cash=Decimal("10000"), filter_resolver=_filters, start_ms=BASE_MS - HOUR_MS, impact_bps=ZERO
    )
    marks = {"SOLUSDT": Decimal("100")}

    dec1 = PortfolioTargetDecisionV2(
        manifest.strategy_id, manifest.strategy_version, manifest.spec_sha256, BASE_MS, {"SOLUSDT": Decimal("0.40")}
    )
    reb.rebalance_decision(dec1, marks=marks)
    old_cid = reb._active_stop_order_id("SOLUSDT")
    assert old_cid is not None

    # Resize to 60 SOL while venue refuses canceling old stop -> MUST report REPLACED_OLD_CANCEL_PENDING!
    ven.refuse_stop_cancel = True
    dec2 = PortfolioTargetDecisionV2(
        manifest.strategy_id,
        manifest.strategy_version,
        manifest.spec_sha256,
        BASE_MS + HOUR_MS,
        {"SOLUSDT": Decimal("0.60")},
    )
    r2 = reb.rebalance_decision(dec2, marks=marks)
    actions = [a.action for a in r2.protective_stop_actions]
    assert "REPLACED_OLD_CANCEL_PENDING" in actions
    assert "REPLACED" not in actions
    assert len(ven.open_orders) == 2
    assert r2.pending_cancel_stop_ids == {"SOLUSDT": (old_cid,)}
    assert reb.checkpoint()["pending_cancel_stop_ids"] == {"SOLUSDT": [old_cid]}

    # Next cycle: venue accepts cancel -> old stop is automatically canceled & reconciled!
    ven.refuse_stop_cancel = False
    dec3 = PortfolioTargetDecisionV2(
        manifest.strategy_id,
        manifest.strategy_version,
        manifest.spec_sha256,
        BASE_MS + 2 * HOUR_MS,
        {"SOLUSDT": Decimal("0.60")},
    )
    r3 = reb.rebalance_decision(dec3, marks=marks)
    assert r3.pending_cancel_stop_ids == {}
    assert len(ven.open_orders) == 1
    assert old_cid not in ven.open_orders
    assert any(a.action == "CANCELED" and a.old_client_order_id == old_cid for a in r3.protective_stop_actions)


# ---------------------------------------------------------------------------
# F5: Honest Partial-Fill Exit & Missing-Filter Flatten Behavior
# ---------------------------------------------------------------------------


def test_f5_partial_fill_40_to_20_sol_flatten_honest_status_and_residual_protection(
    tmp_path: Path,
) -> None:
    m_path, _, manifest = _write_strategy(
        tmp_path / "f5_partial",
        strategy_id="F5_PARTIAL_SOL",
        symbols=("SOLUSDT",),
    )
    ven = _FaultInjectionVenue(initial_cash=Decimal("10000"), impact_bps=ZERO)
    reb = PortfolioRebalancer(
        ManifestLoader().load(m_path),
        venue=ven,
        initial_cash=Decimal("10000"),
        filter_resolver=_filters,
        start_ms=BASE_MS - HOUR_MS,
        impact_bps=ZERO,
    )
    dec1 = PortfolioTargetDecisionV2(
        manifest.strategy_id, manifest.strategy_version, manifest.spec_sha256, BASE_MS, {"SOLUSDT": Decimal("0.40")}
    )
    r1 = reb.rebalance_decision(dec1, marks={"SOLUSDT": Decimal("100")})
    assert r1.positions_after["SOLUSDT"] == Decimal("40")

    # Inject 50% partial fill on FLATTEN -> 40 SOL becomes 20 SOL remaining!
    ven.partial_exit_fraction = Decimal("0.5")
    flat_res = reb.flatten_all(now_ms=BASE_MS + HOUR_MS)
    assert isinstance(flat_res, FlattenResult)
    assert flat_res.all_flattened is False
    assert flat_res.flattened_symbols == ()
    assert len(flat_res) == 0
    assert flat_res.outstanding_positions == {"SOLUSDT": Decimal("20")}
    assert flat_res.symbol_statuses["SOLUSDT"].status == "PARTIAL_EXIT"
    assert flat_res.symbol_statuses["SOLUSDT"].remaining_qty == Decimal("20")
    assert len(flat_res.symbol_statuses["SOLUSDT"].open_exit_order_ids) == 1
    assert "FLATTEN_INCOMPLETE" in flat_res.fault_codes
    # Residual 20 SOL position MUST remain 100% covered by a protective stop!
    assert reb.engine.positions["SOLUSDT"] == Decimal("20")
    assert reb.engine.uncovered_protection_qty("SOLUSDT") == ZERO


def test_f5_missing_filter_btc_short_zero_target_and_flatten_blocked_honestly(
    tmp_path: Path,
) -> None:
    m_path, _, manifest = _write_strategy(
        tmp_path / "f5_filter",
        strategy_id="F5_MISSING_FILTER",
        symbols=("BTCUSDT",),
        execution_profile=ExecutionProfileSpecV2(min_notional_buffer=Decimal("1.02")),
    )
    available = [True]

    def resolver(sym: str, ts_ms: int) -> EffectiveFilterSpec | None:
        if sym == "BTCUSDT" and not available[0]:
            return None
        return _filters(sym, ts_ms)

    reb = PortfolioRebalancer(
        ManifestLoader().load(m_path),
        initial_cash=Decimal("500"),
        filter_resolver=resolver,
        start_ms=BASE_MS - HOUR_MS,
        impact_bps=ZERO,
    )
    marks = {"BTCUSDT": Decimal("50000")}

    # Open BTC short (-0.40 of $500 = -0.004 BTC).
    dec_open = PortfolioTargetDecisionV2(
        manifest.strategy_id, manifest.strategy_version, manifest.spec_sha256, BASE_MS, {"BTCUSDT": Decimal("-0.40")}
    )
    r_open = reb.rebalance_decision(dec_open, marks=marks)
    assert r_open.positions_after["BTCUSDT"] == Decimal("-0.004")
    stop_before = reb._active_stop_order_id("BTCUSDT")
    assert stop_before is not None

    # Filter disappears -> zero-target rebalance MUST NOT silently skip!
    available[0] = False
    dec_zero = PortfolioTargetDecisionV2(
        manifest.strategy_id, manifest.strategy_version, manifest.spec_sha256, BASE_MS + HOUR_MS, {"BTCUSDT": ZERO}
    )
    r_zero = reb.rebalance_decision(dec_zero, marks=marks)
    assert any(f["code"] == "FILTER_UNAVAILABLE_EXIT_BLOCKED" for f in r_zero.faults)
    assert any(s.reason == "FILTER_UNAVAILABLE_EXIT_BLOCKED" for s in r_zero.suppressed)
    assert r_zero.positions_after["BTCUSDT"] == Decimal("-0.004")
    assert reb._active_stop_order_id("BTCUSDT") == stop_before
    assert r_zero.uncovered_protection_qty == ZERO

    # flatten_all MUST also report FILTER_UNAVAILABLE_EXIT_BLOCKED, all_flattened=False, and keep stop!
    flat_res = reb.flatten_all(now_ms=BASE_MS + 2 * HOUR_MS, marks=marks)
    assert flat_res.all_flattened is False
    assert flat_res.flattened_symbols == ()
    assert flat_res.outstanding_positions == {"BTCUSDT": Decimal("-0.004")}
    assert flat_res.symbol_statuses["BTCUSDT"].status == "FILTER_UNAVAILABLE_EXIT_BLOCKED"
    assert "FILTER_UNAVAILABLE_EXIT_BLOCKED" in flat_res.fault_codes
    assert reb._active_stop_order_id("BTCUSDT") == stop_before
    assert reb.engine.uncovered_protection_qty("BTCUSDT") == ZERO


# ---------------------------------------------------------------------------
# F6: Causal S2 Acquisition Cutoff & Reject Future Funding Settlements
# ---------------------------------------------------------------------------


def test_f6_s2_snapshot_rejects_late_fetched_acquisition_point() -> None:
    late_pt = S2SeriesPointV2(
        available_ms=BASE_MS - 1,
        fetched_ms=BASE_MS + HOUR_MS,
        updated_ms=BASE_MS + HOUR_MS,
        value=Decimal("400.5"),
        source="yahoo:QQQ",
    )
    with pytest.raises(StrategyContractError, match="FUTURE_S2_ACQUISITION_POINT"):
        S2SnapshotV2(as_of_ms=BASE_MS, series={"qqq": (late_pt,)})

    # Once as_of_ms >= fetched_ms, snapshot constructs cleanly, and latest_fresh respects now_ms cutoff.
    snap = S2SnapshotV2(as_of_ms=BASE_MS + HOUR_MS, series={"qqq": (late_pt,)})
    assert snap.latest_fresh("qqq", now_ms=BASE_MS) is None
    assert snap.latest_fresh("qqq", now_ms=BASE_MS + HOUR_MS) == late_pt


def test_f6_future_funding_settlement_rejected_with_zero_state_mutation(tmp_path: Path) -> None:
    m_path, _, manifest = _write_strategy(
        tmp_path / "f6_fund",
        strategy_id="F6_FUNDING_CAUSAL",
        symbols=("SOLUSDT",),
    )
    reb = PortfolioRebalancer(
        ManifestLoader().load(m_path),
        initial_cash=Decimal("10000"),
        filter_resolver=_filters,
        start_ms=BASE_MS - HOUR_MS,
        impact_bps=ZERO,
    )
    marks = {"SOLUSDT": Decimal("100")}
    dec1 = PortfolioTargetDecisionV2(
        manifest.strategy_id, manifest.strategy_version, manifest.spec_sha256, BASE_MS, {"SOLUSDT": Decimal("0.40")}
    )
    reb.rebalance_decision(dec1, marks=marks)

    cash_before = reb.engine.cash
    funding_before = reb.engine.total_funding_usdt
    ledger_funding_before = len(reb.engine.ledger.funding_events)
    assert isinstance(reb.venue, SimulatedTakerVenue)
    venue_funding_before = len(reb.venue.funding_settlements)
    cycles_before = reb.cycle_count

    dec2 = PortfolioTargetDecisionV2(
        manifest.strategy_id,
        manifest.strategy_version,
        manifest.spec_sha256,
        BASE_MS + HOUR_MS,
        {"SOLUSDT": Decimal("0.40")},
    )
    # Mix one valid settlement and one future-hour settlement -> entire call MUST fail before ANY mutation!
    with pytest.raises(StrategyContractError, match="FUTURE_FUNDING_SETTLEMENT"):
        reb.rebalance_decision(
            dec2,
            marks=marks,
            funding=(
                (BASE_MS + HOUR_MS, "SOLUSDT", Decimal("0.0001"), Decimal("100")),
                (BASE_MS + 2 * HOUR_MS, "SOLUSDT", Decimal("0.001"), Decimal("100")),
            ),
        )

    assert reb.engine.cash == cash_before
    assert reb.engine.total_funding_usdt == funding_before
    assert len(reb.engine.ledger.funding_events) == ledger_funding_before
    assert len(reb.venue.funding_settlements) == venue_funding_before
    assert reb.cycle_count == cycles_before

    # Negative funding timestamp also fails closed with zero mutation.
    with pytest.raises(StrategyContractError, match="FUTURE_FUNDING_SETTLEMENT"):
        reb.rebalance_decision(
            dec2,
            marks=marks,
            funding=((-1, "SOLUSDT", Decimal("0.001"), Decimal("100")),),
        )
    assert reb.engine.cash == cash_before


def test_f6_run_cycle_rejects_future_funding_without_mutating_state_and_clean_retry_matches(
    tmp_path: Path,
) -> None:
    """Astra R2 F6 witness: run_cycle rejecting t+1ms funding must NOT advance self.state."""
    from quant_core.strategy_v2 import BarV2, CrossAssetFrameV2

    m_path, _, _ = _write_strategy(
        tmp_path / "f6_run_cycle",
        strategy_id="F6_RUN_CYCLE_ATOMIC",
        symbols=("SOLUSDT",),
        weights={"SOLUSDT": "0.35"},
    )
    loaded = ManifestLoader().load(m_path)
    reb_retry = PortfolioRebalancer(loaded, initial_cash=Decimal("5000"), start_ms=BASE_MS)
    reb_clean = PortfolioRebalancer(loaded, initial_cash=Decimal("5000"), start_ms=BASE_MS)

    bar = BarV2(
        open_ms=BASE_MS - HOUR_MS,
        end_ms=BASE_MS,
        open=Decimal("100"),
        high=Decimal("101"),
        low=Decimal("99"),
        close=Decimal("100"),
        volume=Decimal("1000"),
    )
    frame = CrossAssetFrameV2(
        generation_id=GEN_SHA,
        cycle_ms=BASE_MS,
        bar_cutoff_ms=BASE_MS,
        symbols=("SOLUSDT",),
        evidence_lane="DEV",
        source_origin="REMEDIATION_TEST",
        source_publication_sha256=PUB_SHA,
        bars={"SOLUSDT": {"1h": (bar,)}},
    )

    state_before = reb_retry.state
    ckpt_before = reb_retry.checkpoint()
    # Reject funding 1 ms past cutoff -> ZERO mutation to self.state or checkpoint.
    with pytest.raises(StrategyContractError, match="FUTURE_FUNDING_SETTLEMENT"):
        reb_retry.run_cycle(
            frame,
            funding=((BASE_MS + 1, "SOLUSDT", Decimal("0.0001"), Decimal("100")),),
        )
    assert reb_retry.state is state_before
    assert reb_retry.checkpoint()["state_json"] == ckpt_before["state_json"]
    assert reb_retry.checkpoint()["state_sha256"] == ckpt_before["state_sha256"]
    assert reb_retry.cycle_count == 0

    # Retrying the identical frame with valid (empty) funding must match a clean first cycle bit-for-bit.
    res_retry = reb_retry.run_cycle(frame)
    res_clean = reb_clean.run_cycle(frame)
    assert res_retry.state_sha256 is not None
    assert res_retry.state_sha256 == res_clean.state_sha256
    assert reb_retry.checkpoint()["state_json"] == reb_clean.checkpoint()["state_json"]
    assert reb_retry.checkpoint()["state_sha256"] == reb_clean.checkpoint()["state_sha256"]


# ---------------------------------------------------------------------------
# F7: Persist & Verify Effective Execution Profile Overrides Across Restart
# ---------------------------------------------------------------------------


def test_f7_restart_restores_effective_profile_102_and_rejects_conflicting_override(
    tmp_path: Path,
) -> None:
    # Manifest defaults to archive buffer 1.12; runtime overrides to live 1.02.
    m_path, _, manifest = _write_strategy(
        tmp_path / "f7_restart",
        strategy_id="F7_PROFILE_RESTART",
        symbols=("BTCUSDT",),
        execution_profile=ExecutionProfileSpecV2(
            deadband_abs=ZERO,
            deadband_rel=ZERO,
            min_notional_buffer=Decimal("1.12"),
        ),
    )
    loaded = ManifestLoader().load(m_path)
    override_102 = dataclasses.replace(
        manifest.execution_profile, min_notional_buffer=Decimal("1.02")
    )
    ckpt = tmp_path / "ckpt.json"
    ledger = tmp_path / "ledger.jsonl"

    ven = SimulatedTakerVenue(initial_cash=Decimal("500"), impact_bps=ZERO)
    reb = PortfolioRebalancer(
        loaded,
        venue=ven,
        execution_profile=override_102,
        initial_cash=Decimal("500"),
        filter_resolver=_filters,
        start_ms=BASE_MS - HOUR_MS,
        impact_bps=ZERO,
        ledger_jsonl_path=ledger,
    )
    # Cycle 1: stay flat, persist checkpoint + ledger.
    dec1 = PortfolioTargetDecisionV2(
        manifest.strategy_id, manifest.strategy_version, manifest.spec_sha256, BASE_MS, {"BTCUSDT": ZERO}
    )
    reb.rebalance_decision(dec1, marks={"BTCUSDT": Decimal("52500")})
    reb.save_checkpoint(ckpt, ledger_jsonl_path=ledger)

    # Restore WITHOUT passing execution_profile -> MUST restore bound 1.02 buffer (NOT 1.12)!
    restored = PortfolioRebalancer.restore_from_files(
        loaded,
        checkpoint_path=ckpt,
        ledger_jsonl_path=ledger,
        venue=ven,
        filter_resolver=_filters,
        impact_bps=ZERO,
    )
    assert restored.profile.min_notional_buffer == Decimal("1.02")
    rec = restored.engine.run_restart_recovery(
        ven.query_account_snapshot(checkpoint_ns=(BASE_MS + 1_000) * NS_PER_MS)
    )
    assert rec.zero_diff is True

    # Post-restart BTC threshold order: equity=$500, BTC=$52,500, weight=0.22 -> $115.5 raw ->
    # floor_qty = 0.002 BTC = $105 notional!
    # Under bound 1.02 ($102 floor): FILLS 0.002 BTC! (Under 1.12 / $112 floor it would suppress!)
    dec2 = PortfolioTargetDecisionV2(
        manifest.strategy_id,
        manifest.strategy_version,
        manifest.spec_sha256,
        BASE_MS + HOUR_MS,
        {"BTCUSDT": Decimal("0.22")},
    )
    r2 = restored.rebalance_decision(dec2, marks={"BTCUSDT": Decimal("52500")})
    assert r2.suppressed == ()
    assert r2.positions_after["BTCUSDT"] == Decimal("0.002")
    assert r2.uncovered_protection_qty == ZERO

    # Conflicting override on restore MUST fail closed!
    conflict_112 = dataclasses.replace(
        manifest.execution_profile, min_notional_buffer=Decimal("1.12")
    )
    with pytest.raises(StrategyContractError, match="CHECKPOINT_EXECUTION_PROFILE_MISMATCH"):
        PortfolioRebalancer.restore_from_files(
            loaded,
            checkpoint_path=ckpt,
            ledger_jsonl_path=ledger,
            venue=ven,
            filter_resolver=_filters,
            execution_profile=conflict_112,
            impact_bps=ZERO,
        )

    # Tampered checkpoint execution profile digest MUST fail closed!
    tampered_ckpt = tmp_path / "tampered_ckpt.json"
    raw_ck = json.loads(ckpt.read_text(encoding="utf-8"))
    raw_ck["effective_execution_profile_sha256"] = "0" * 64
    tampered_ckpt.write_text(json.dumps(raw_ck), encoding="utf-8")
    with pytest.raises(StrategyContractError, match="CHECKPOINT_EXECUTION_PROFILE_MISMATCH"):
        PortfolioRebalancer.restore_from_files(
            loaded,
            checkpoint_path=tampered_ckpt,
            ledger_jsonl_path=ledger,
            venue=ven,
            filter_resolver=_filters,
            impact_bps=ZERO,
        )


# ---------------------------------------------------------------------------
# F10: Reject Impossible Taker Volume Identities
# ---------------------------------------------------------------------------


def test_f10_hourly_feature_bar_rejects_impossible_taker_volume_identities() -> None:
    # Astra witness: volume=22, taker_buy=23 fails closed!
    with pytest.raises(StrategyContractError, match="INVALID_TAKER_VOLUME_IDENTITY"):
        HourlyFeatureBarV2(
            open_ms=BASE_MS - HOUR_MS,
            end_ms=BASE_MS,
            open=Decimal("10"),
            high=Decimal("11"),
            low=Decimal("8"),
            close=Decimal("9"),
            volume=Decimal("22"),
            quote_volume=Decimal("222"),
            taker_buy_volume=Decimal("23"),
        )

    # Explicit taker_sell_volume > volume fails closed.
    with pytest.raises(StrategyContractError, match="INVALID_TAKER_VOLUME_IDENTITY"):
        HourlyFeatureBarV2(
            open_ms=BASE_MS - HOUR_MS,
            end_ms=BASE_MS,
            open=Decimal("10"),
            high=Decimal("11"),
            low=Decimal("8"),
            close=Decimal("9"),
            volume=Decimal("22"),
            taker_buy_volume=Decimal("0"),
            taker_sell_volume=Decimal("23"),
        )

    # Explicit taker_buy + taker_sell != volume fails closed.
    with pytest.raises(StrategyContractError, match="INVALID_TAKER_VOLUME_IDENTITY"):
        HourlyFeatureBarV2(
            open_ms=BASE_MS - HOUR_MS,
            end_ms=BASE_MS,
            open=Decimal("10"),
            high=Decimal("11"),
            low=Decimal("8"),
            close=Decimal("9"),
            volume=Decimal("22"),
            taker_buy_volume=Decimal("12"),
            taker_sell_volume=Decimal("12"),
        )

    # Tiny documented venue rounding within tol = 1e-8 * max(1, volume) succeeds cleanly.
    ok_tol = HourlyFeatureBarV2(
        open_ms=BASE_MS - HOUR_MS,
        end_ms=BASE_MS,
        open=Decimal("10"),
        high=Decimal("11"),
        low=Decimal("8"),
        close=Decimal("9"),
        volume=Decimal("22"),
        taker_buy_volume=Decimal("22.0000001"),
    )
    assert ok_tol.taker_sell_volume == ZERO

    # Exact identity succeeds cleanly.
    ok_exact = HourlyFeatureBarV2(
        open_ms=BASE_MS - HOUR_MS,
        end_ms=BASE_MS,
        open=Decimal("10"),
        high=Decimal("11"),
        low=Decimal("8"),
        close=Decimal("9"),
        volume=Decimal("22"),
        taker_buy_volume=Decimal("12"),
        taker_sell_volume=Decimal("10"),
    )
    assert ok_exact.taker_buy_volume == Decimal("12")
    assert ok_exact.taker_sell_volume == Decimal("10")
