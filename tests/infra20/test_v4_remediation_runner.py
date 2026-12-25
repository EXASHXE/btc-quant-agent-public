"""Targeted offline QA remediation tests for F2, F3 (worker side), and F5 (worker side).

Covers:
  - F2 (P1): Complete decoupling of V2 BurnInRunner / CLI / PilotRuntime from legacy `P`,
    fail-closed rejection of mixed legacy `P` + V4 identities, and atomic config-only
    hot-swap (DEF-3M -> BAL-3M -> DEF-3M) switching BOTH execution worker AND shadow lane
    ONLY when flat (rejecting non-flat hot-swap fail-closed).
  - F3 Worker Side (P1): Defense-in-depth enforcement of HOLD_STRATEGY_IDS, full
    `loaded.manifest == loaded.plugin.manifest_v2` equality, and verified bound
    `governance_ceiling` (never trusting an unbound outer manifest/ceiling).
  - F5 Worker Side (P1): Post-flatten verification of ZERO final positions and zero
    open/pending exit orders, honest propagation of partial-fill exits (`PARTIAL_EXIT` /
    `FLATTEN_INCOMPLETE`, `remaining_qty`) and unavailable-filter exits
    (`FILTER_UNAVAILABLE_EXIT_BLOCKED`, `outstanding_positions`, `all_flattened=False`).
"""

from __future__ import annotations

import dataclasses
import json
import types
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from quant_api import pilot1_feed
from quant_api.config import Config
from quant_api.execution_worker import ExecutionWorker
from quant_api.market_feed_v2 import ONE_HOUR_MS
from quant_api.pilot1 import ACTIVE_MANIFESTS_RELPATH, PilotRuntime
from quant_api.pilot1_feed import BurnInRunner
from quant_api.push.notifier import Notification, PushNotifier
from quant_api.terminal_store import TerminalStore

from quant_core.execution_kernel import (
    PINNED_PROXY_TERMINAL_FILTERS,
    ZERO,
    ExecutionDisabledError,
    IntentKind,
    OrderState,
)
from quant_core.execution_kernel.filters import build_offline_exchange_info_fixtures
from quant_core.manifest_loader import (
    ACTIVE_MANIFESTS_SCHEMA,
    HOLD_STRATEGY_IDS,
    LoadedPortfolioPlugin,
    ManifestLoader,
    ManifestLoadError,
    ManifestRegistry,
    compute_file_sha256,
)
from quant_core.pilot1 import PRIMARY
from quant_core.portfolio_rebalancer import SimulatedTakerVenue, VenueOrderResult
from quant_core.portfolio_v2 import (
    DEFAULT_S2_MAX_STALENESS_MS,
    CandidateManifestV2,
    CatastropheStopSpecV2,
    ExecutionProfileSpecV2,
    HourlyFeatureBarV2,
)
from quant_core.shadow_v2 import ShadowIsolationError
from quant_core.strategy_contracts import StrategyContractError
from quant_core.strategy_v2 import CrossAssetFrameV2
from quant_transport.clock import Sample
from quant_transport.routes import (
    FUNDING,
    HOST,
    INSTRUMENTS,
    INTERVALS,
    KLINES,
    MARK,
    PREMIUM_KLINES,
    TIME,
)

# Strictly inside DEV domain (< 2026-05-01 UTC): 2026-01-15T00:00:00Z
DEV_SLOT_0_MS = 1_768_435_200_000
SYMBOLS_3 = ("BTCUSDT", "ETHUSDT", "SOLUSDT")


@dataclass
class _FakeClock:
    wall_ms: int
    mono_ms: int = 10_000_000

    def now(self) -> int:
        return self.wall_ms

    def sample(self) -> Sample:
        s = Sample(self.wall_ms, self.mono_ms)
        self.wall_ms += 2
        self.mono_ms += 2
        return s

    def advance_to(self, target_wall_ms: int) -> None:
        delta = max(0, target_wall_ms - self.wall_ms)
        self.wall_ms += delta
        self.mono_ms += delta


class _CaptureAdapter:
    def __init__(self) -> None:
        self.sent: list[Notification] = []

    def send(self, notification: Notification) -> str | None:
        self.sent.append(notification)
        return f"ack-{len(self.sent)}"


def _write_v4_strategy(
    directory: Path,
    *,
    strategy_id: str,
    plugin_filename: str,
    weights: dict[str, str],
    governance_ceiling: str = "ELIGIBLE_ALLOWED",
    primary_cadence: str = "1h",
    active_cadence: str = "5m",
    data_pins: dict[str, str] | None = None,
    s2_max_staleness_ms: int = DEFAULT_S2_MAX_STALENESS_MS,
) -> tuple[Path, Path, CandidateManifestV2]:
    """Write a deterministic pure-stdlib ABI-V4 plugin + SHA-256 bound manifest."""
    directory.mkdir(parents=True, exist_ok=True)
    plugin_path = directory / plugin_filename
    weights_literal = repr(dict(sorted(weights.items())))
    plugin_src = f'''"""Deterministic V4 test portfolio plugin."""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Mapping

from quant_core.portfolio_v2 import (
    PORTFOLIO_STATE_SYMBOL,
    CandidateManifestV2,
    PortfolioTargetDecisionV2,
)
from quant_core.strategy_v2 import CrossAssetFrameV2, StrategyStateV2

_WEIGHTS = {weights_literal}


class TestPortfolioPlugin:
    def __init__(self, manifest: CandidateManifestV2) -> None:
        self._manifest = manifest

    @property
    def manifest_v2(self) -> CandidateManifestV2:
        return self._manifest

    def initial_state(self, now_ms: int) -> StrategyStateV2:
        return StrategyStateV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            symbol=PORTFOLIO_STATE_SYMBOL,
            state_version=1,
            updated_ms=now_ms,
            payload={{"bars_seen": 0}},
        )

    def evaluate_portfolio_v2(
        self,
        frame: CrossAssetFrameV2,
        *,
        state: StrategyStateV2 | None = None,
        positions: Mapping[str, Any] | None = None,
        equity_usdt: Decimal | None = None,
        filter_specs: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> PortfolioTargetDecisionV2:
        del positions, equity_usdt, filter_specs
        prev = state or self.initial_state(frame.cycle_ms)
        bars_seen = int(prev.payload.get("bars_seen", 0)) + 1
        next_state = StrategyStateV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            symbol=PORTFOLIO_STATE_SYMBOL,
            state_version=prev.state_version + 1,
            updated_ms=frame.cycle_ms,
            payload={{"bars_seen": bars_seen}},
        )
        targets = {{s: Decimal(_WEIGHTS.get(s, "0")) for s in self._manifest.symbols}}
        stops = {{}}
        for sym, w in targets.items():
            if w == 0:
                continue
            bar = frame.bars[sym]["1h"][-1]
            px = Decimal(str(bar.close))
            stops[sym] = self._manifest.catastrophe_stop.compute_stop_price(
                side=1 if w > 0 else -1,
                reference_px=px,
                leverage=abs(w),
            )
        return PortfolioTargetDecisionV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            decision_ms=frame.bar_cutoff_ms,
            target_weights=targets,
            catastrophe_stops=stops,
            next_state=next_state,
        )
'''
    plugin_path.write_text(plugin_src, encoding="utf-8")
    art_sha = compute_file_sha256(plugin_path)
    manifest = CandidateManifestV2.build(
        strategy_id=strategy_id,
        strategy_version="1.0.0",
        plugin_module=plugin_filename,
        plugin_class="TestPortfolioPlugin",
        symbols=SYMBOLS_3,
        primary_cadence=primary_cadence,
        active_cadence=active_cadence,
        warmup_bars={"1h": 1},
        required_s2_series=(),
        s2_max_staleness_ms=s2_max_staleness_ms,
        parameters={"fixed_weights": dict(sorted(weights.items()))},
        execution_profile=ExecutionProfileSpecV2(
            profile_id=f"prof_{strategy_id}",
            min_notional_buffer=Decimal("1.02"),
        ),
        catastrophe_stop=CatastropheStopSpecV2(),
        governance_ceiling=governance_ceiling,
        artifact_sha256=art_sha,
        data_pins=data_pins or {},
    )
    manifest_path = directory / "candidate_manifest.json"
    manifest_path.write_text(manifest.to_json(), encoding="utf-8")
    return manifest_path, plugin_path, manifest


def _make_v4_frame(
    slot_ms: int,
    marks: dict[str, Decimal],
    *,
    tag: str = "0",
) -> CrossAssetFrameV2:
    bars = {}
    for sym in SYMBOLS_3:
        px = marks[sym]
        bar = HourlyFeatureBarV2(
            open_ms=slot_ms - ONE_HOUR_MS,
            end_ms=slot_ms,
            open=px,
            high=px * Decimal("1.01"),
            low=px * Decimal("0.99"),
            close=px,
            volume=Decimal("100"),
            quote_volume=px * Decimal("100"),
            taker_buy_volume=Decimal("55"),
            taker_sell_volume=Decimal("45"),
            rv_5m=Decimal("0.001"),
            up_rv_5m=Decimal("0.0005"),
            dn_rv_5m=Decimal("0.0005"),
            prem_mean=Decimal("0"),
            tradable=True,
            source={"finality": "COMPLETE", "gk_5m": "0.0001"},
        )
        bars[sym] = {"1h": (bar,)}
    pub = f"{int(tag):064x}" if tag.isdigit() else ("a" * 63 + tag[:1])
    return CrossAssetFrameV2(
        generation_id=pub,
        cycle_ms=slot_ms,
        bar_cutoff_ms=slot_ms,
        symbols=SYMBOLS_3,
        evidence_lane="DEV",
        source_origin="test_v4_remediation_runner",
        source_publication_sha256=pub,
        bars=bars,
        availability_mask={s: {"1h": True} for s in SYMBOLS_3},
        context={},
    )


class _MockV2BurnInFeed:
    """Minimal V2-compatible feed driving BurnInRunner.poll() on synthetic hourly frames."""

    def __init__(self, clock: _FakeClock, marks: dict[str, Decimal]) -> None:
        self._clock = clock
        self._marks = dict(marks)
        self.built_slots: list[int] = []
        self._seq = 0

    def clock(self) -> int:
        return self._clock.now()

    def sync_venue_time(self):
        t = self._clock.now()
        return types.SimpleNamespace(lower_ms=t, upper_ms=t + 2)

    def venue_now(self):
        return self.sync_venue_time()

    def venue_clock_telemetry(self, vt):
        return (0, int(vt.upper_ms - vt.lower_ms))

    def check_holdout_warmup_boundary(self, slot: int) -> None:
        del slot

    def ensure_filters(self) -> None:
        return None

    def resolve_filter(self, symbol: str, _ts_ms: int):
        return PINNED_PROXY_TERMINAL_FILTERS.get(symbol)

    def build_slot(self, slot: int, *, latest: bool, venue_time=None):
        del latest, venue_time
        self._seq += 1
        self.built_slots.append(slot)
        frame = _make_v4_frame(slot, self._marks, tag=str(self._seq))
        return frame, dict(self._marks), ()


def _write_active_registry(
    state_root: Path,
    *,
    primary_manifest: Path | None,
    shadow_manifests: list[Path],
    tiers: list[str] | None = None,
) -> Path:
    reg_path = state_root / ACTIVE_MANIFESTS_RELPATH
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    doc: dict[str, Any] = {
        "schema_version": ACTIVE_MANIFESTS_SCHEMA,
        "shadow_manifests": [str(p) for p in shadow_manifests],
        "shadow_tiers_usdt": tiers or ["500", "5000"],
    }
    if primary_manifest is not None:
        doc["primary_manifest"] = str(primary_manifest)
    reg_path.write_text(json.dumps(doc), encoding="utf-8")
    return reg_path


# ===========================================================================
# F2 (P1): Decouple V2 Burn-In Runner from Legacy `P` & Atomic Flat Hot-Swap
# ===========================================================================


def test_f2_v2_runner_shadow_only_registry_zero_keyerror_p(tmp_path: Path) -> None:
    """Reproduce Astra's exact runner probe: shadow-only V4 registry runs with zero KeyError('P')."""
    def_m, _, _ = _write_v4_strategy(
        tmp_path / "strats" / "def",
        strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
        plugin_filename="def_plugin.py",
        weights={"BTCUSDT": "0.15", "ETHUSDT": "0.20", "SOLUSDT": "0.15"},
        governance_ceiling="SHADOW_ONLY",
    )
    state_root = tmp_path / "state"
    _write_active_registry(state_root, primary_manifest=None, shadow_manifests=[def_m])

    clock = _FakeClock(wall_ms=DEV_SLOT_0_MS + 30_000)
    marks = {"BTCUSDT": Decimal("50000"), "ETHUSDT": Decimal("2000"), "SOLUSDT": Decimal("100")}
    cfg = Config(state_root, trade_mode="SIMULATION")
    store = TerminalStore(cfg.terminal_db)
    adapter = _CaptureAdapter()
    notifier = PushNotifier(store, adapter, clock.now)
    feed = _MockV2BurnInFeed(clock, marks)

    worker = ExecutionWorker(
        cfg,
        now=clock.now,
        notifier=notifier,
        filter_resolver=feed.resolve_filter,
    )
    assert worker.pilot_enabled is False
    assert worker.portfolio_enabled is False
    assert worker.manifest_registry is not None

    runtime = PilotRuntime(cfg, worker, filter_resolver=feed.resolve_filter)
    assert runtime.uses_v4_manifests is True

    runner = BurnInRunner(feed, runtime, notifier)
    summary = runner.poll()
    assert summary is not None
    assert summary["last_slot_ms"] == DEV_SLOT_0_MS
    assert summary["cursor_lag_slots"] == 0
    assert summary["live_slot_count"] == 1
    assert runtime.portfolio_lane is not None
    cycles = runtime.portfolio_lane.list_portfolio_cycles()
    assert len(cycles) == 1
    assert cycles[0].strategy_id == "SP2_DEFENSIVE_RB5_R1B_3M"
    # Live notifications derived from active V4 manifest (NEVER 'P').
    opp_notifs = [n for n in adapter.sent if n.severity == "OPPORTUNITY"]
    assert len(opp_notifs) == 3
    assert all(n.episode_id.startswith("SP2_DEFENSIVE_RB5_R1B_3M:") for n in opp_notifs)

    # Second poll at same slot is idempotent (no duplicate cycles).
    summary2 = runner.poll()
    assert summary2["last_slot_ms"] == DEV_SLOT_0_MS
    assert len(runtime.portfolio_lane.list_portfolio_cycles()) == 1


def test_f2_reject_mixed_legacy_p_and_v4_identities_fail_closed(tmp_path: Path) -> None:
    """Mixed legacy `P` + V4 portfolio identities fail closed across worker, runtime, and CLI."""
    def_m, _, _ = _write_v4_strategy(
        tmp_path / "strats" / "def",
        strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
        plugin_filename="def_plugin.py",
        weights={"ETHUSDT": "0.20"},
        governance_ceiling="ELIGIBLE_ALLOWED",
    )

    # 1. ExecutionWorker with pilot_strategy_id=PRIMARY when active_manifests.json exists on disk.
    state_mixed = tmp_path / "state_mixed"
    reg_path = _write_active_registry(state_mixed, primary_manifest=def_m, shadow_manifests=[def_m])
    cfg_mixed = Config(state_mixed, trade_mode="SIMULATION")
    with pytest.raises(ExecutionDisabledError, match="CONFLICTING_LEGACY_PILOT_AND_V4_MANIFEST"):
        ExecutionWorker(cfg_mixed, pilot_strategy_id=PRIMARY)

    # 2. ExecutionWorker with explicit pilot_strategy_id=PRIMARY + manifest_config.
    cfg_clean = Config(tmp_path / "state_clean", trade_mode="SIMULATION")
    with pytest.raises(ExecutionDisabledError, match="CONFLICTING_LEGACY_PILOT_AND_V4_MANIFEST"):
        ExecutionWorker(cfg_clean, pilot_strategy_id=PRIMARY, manifest_config=reg_path)

    # 3. PilotRuntime given legacy P worker + V4 manifest_config.
    legacy_worker = ExecutionWorker(cfg_clean, pilot_strategy_id=PRIMARY)
    with pytest.raises(ExecutionDisabledError, match="CONFLICTING_LEGACY_PILOT_AND_V4_MANIFEST"):
        PilotRuntime(cfg_clean, legacy_worker, manifest_config=reg_path)

    # 4. CLI --feed-version v1 with V4 active_manifests.json fails closed.
    with pytest.raises(ExecutionDisabledError, match="CONFLICTING_LEGACY_PILOT_AND_V4_MANIFEST"):
        pilot1_feed.main(
            [
                "--state-root",
                str(state_mixed),
                "--trade-mode",
                "SIMULATION",
                "--feed-version",
                "v1",
                "--once",
            ],
            clock=lambda: DEV_SLOT_0_MS + 30_000,
        )

    # 5. CLI --feed-version v2 without V4 manifests fails closed (never falls back to legacy P).
    with pytest.raises(ExecutionDisabledError, match="V2_FEED_REQUIRES_V4_MANIFESTS"):
        pilot1_feed.main(
            [
                "--state-root",
                str(tmp_path / "state_no_v4"),
                "--trade-mode",
                "SIMULATION",
                "--feed-version",
                "v2",
                "--once",
            ],
            clock=lambda: DEV_SLOT_0_MS + 30_000,
        )


def test_f2_actual_v2_burnin_runner_poll_hot_swap_def_bal_def_atomic(tmp_path: Path) -> None:
    """Drive actual BurnInRunner.poll(): DEF -> non-flat reject -> flat swap BAL -> non-flat reject -> flat swap DEF."""
    def_m, _, def_spec = _write_v4_strategy(
        tmp_path / "strats" / "def",
        strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
        plugin_filename="def_plugin.py",
        weights={"ETHUSDT": "0.25", "SOLUSDT": "0.25"},
        governance_ceiling="ELIGIBLE_ALLOWED",
    )
    bal_m, _, bal_spec = _write_v4_strategy(
        tmp_path / "strats" / "bal",
        strategy_id="SP2_BALANCED_RB5_R1B_3M",
        plugin_filename="bal_plugin.py",
        weights={"ETHUSDT": "-0.35", "SOLUSDT": "0.45"},
        governance_ceiling="ELIGIBLE_ALLOWED",
    )

    state_root = tmp_path / "state_hotswap"
    _write_active_registry(state_root, primary_manifest=def_m, shadow_manifests=[def_m])

    clock = _FakeClock(wall_ms=DEV_SLOT_0_MS + 30_000)
    marks = {"BTCUSDT": Decimal("50000"), "ETHUSDT": Decimal("2000"), "SOLUSDT": Decimal("100")}
    cfg = Config(state_root, trade_mode="SIMULATION", build_pin="f2-hotswap")
    store = TerminalStore(cfg.terminal_db)
    adapter = _CaptureAdapter()
    notifier = PushNotifier(store, adapter, clock.now)
    feed = _MockV2BurnInFeed(clock, marks)

    worker = ExecutionWorker(
        cfg,
        now=clock.now,
        notifier=notifier,
        initial_cash=Decimal("1000"),
        filter_resolver=feed.resolve_filter,
        rebalance_impact_bps=Decimal("0"),
    )
    runtime = PilotRuntime(cfg, worker, filter_resolver=feed.resolve_filter)
    runner = BurnInRunner(feed, runtime, notifier)

    # --- Phase 1: DEF cycle via actual BurnInRunner.poll() ---
    s0 = runner.poll()
    assert s0["last_slot_ms"] == DEV_SLOT_0_MS
    assert worker.loaded_primary is not None
    assert worker.loaded_primary.strategy_id == "SP2_DEFENSIVE_RB5_R1B_3M"
    assert runtime.manifest_registry is not None
    assert runtime.manifest_registry.primary.strategy_id == "SP2_DEFENSIVE_RB5_R1B_3M"
    assert worker.engine.positions["ETHUSDT"] > ZERO
    assert worker.engine.positions["SOLUSDT"] > ZERO
    assert worker.engine.total_uncovered_protection_qty() == ZERO
    assert runtime.portfolio_lane is not None
    assert [c.strategy_id for c in runtime.portfolio_lane.list_portfolio_cycles()] == [
        "SP2_DEFENSIVE_RB5_R1B_3M"
    ]

    # --- Phase 2: Non-flat hot-swap DEF -> BAL MUST fail closed atomically ---
    _write_active_registry(state_root, primary_manifest=bal_m, shadow_manifests=[bal_m])
    with pytest.raises(StrategyContractError, match="HOT_SWAP_REQUIRES_FLAT_POSITIONS"):
        runtime.reload_manifests()
    # Both worker AND shadow registry remain untouched on DEF!
    assert worker.loaded_primary.strategy_id == "SP2_DEFENSIVE_RB5_R1B_3M"
    assert runtime.manifest_registry.primary.strategy_id == "SP2_DEFENSIVE_RB5_R1B_3M"
    assert runtime.manifest_registry.shadow[0].strategy_id == "SP2_DEFENSIVE_RB5_R1B_3M"

    # Also rejected when poll() detects the config change on disk while still non-flat!
    clock.advance_to(DEV_SLOT_0_MS + ONE_HOUR_MS + 30_000)
    with pytest.raises(StrategyContractError, match="HOT_SWAP_REQUIRES_FLAT_POSITIONS"):
        runner.poll()
    assert worker.loaded_primary.strategy_id == "SP2_DEFENSIVE_RB5_R1B_3M"
    assert runtime.manifest_registry.primary.strategy_id == "SP2_DEFENSIVE_RB5_R1B_3M"

    # --- Phase 3: Flatten cleanly -> poll() atomically switches BOTH worker & shadow to BAL ---
    flat1 = worker.execute_command(
        command_id="flat-def-1",
        idempotency_key="flat-def-1",
        command_type="FLATTEN_REDUCE_ONLY",
        payload={"confirm": True},
    )
    assert flat1["accepted"] is True and flat1["all_flattened"] is True
    assert flat1["status"] == "FLATTENED"
    assert worker.is_flat() is True

    s1 = runner.poll()
    assert s1["last_slot_ms"] == DEV_SLOT_0_MS + ONE_HOUR_MS
    assert worker.loaded_primary.strategy_id == "SP2_BALANCED_RB5_R1B_3M"
    assert worker.loaded_primary.spec_sha256 == bal_spec.spec_sha256
    assert runtime.manifest_registry.primary.strategy_id == "SP2_BALANCED_RB5_R1B_3M"
    assert runtime.manifest_registry.shadow[0].strategy_id == "SP2_BALANCED_RB5_R1B_3M"
    # BAL shorts ETH (-0.35) and longs SOL (+0.45)!
    assert worker.engine.positions["ETHUSDT"] < ZERO
    assert worker.engine.positions["SOLUSDT"] > ZERO
    assert worker.engine.total_uncovered_protection_qty() == ZERO
    cycles_after_bal = runtime.portfolio_lane.list_portfolio_cycles()
    assert any(
        c.strategy_id == "SP2_BALANCED_RB5_R1B_3M"
        and c.bar_cutoff_ms == DEV_SLOT_0_MS + ONE_HOUR_MS
        for c in cycles_after_bal
    )

    # --- Phase 4: Non-flat hot-swap BAL -> DEF MUST fail closed atomically ---
    _write_active_registry(state_root, primary_manifest=def_m, shadow_manifests=[def_m])
    clock.advance_to(DEV_SLOT_0_MS + 2 * ONE_HOUR_MS + 30_000)
    with pytest.raises(StrategyContractError, match="HOT_SWAP_REQUIRES_FLAT_POSITIONS"):
        runner.poll()
    assert worker.loaded_primary.strategy_id == "SP2_BALANCED_RB5_R1B_3M"
    assert runtime.manifest_registry.primary.strategy_id == "SP2_BALANCED_RB5_R1B_3M"
    assert worker.engine.positions["ETHUSDT"] < ZERO

    # --- Phase 5: Flatten cleanly -> poll() atomically switches BOTH worker & shadow back to DEF ---
    flat2 = worker.execute_command(
        command_id="flat-bal-1",
        idempotency_key="flat-bal-1",
        command_type="FLATTEN_REDUCE_ONLY",
        payload={"confirm": True},
    )
    assert flat2["accepted"] is True and flat2["all_flattened"] is True
    assert worker.is_flat() is True

    s2 = runner.poll()
    assert s2["last_slot_ms"] == DEV_SLOT_0_MS + 2 * ONE_HOUR_MS
    assert worker.loaded_primary.strategy_id == "SP2_DEFENSIVE_RB5_R1B_3M"
    assert worker.loaded_primary.spec_sha256 == def_spec.spec_sha256
    assert runtime.manifest_registry.primary.strategy_id == "SP2_DEFENSIVE_RB5_R1B_3M"
    assert runtime.manifest_registry.shadow[0].strategy_id == "SP2_DEFENSIVE_RB5_R1B_3M"
    # Back on DEF: longs BOTH ETH (+0.25) and SOL (+0.25)!
    assert worker.engine.positions["ETHUSDT"] > ZERO
    assert worker.engine.positions["SOLUSDT"] > ZERO
    assert worker.engine.total_uncovered_protection_qty() == ZERO
    cycles_after_def2 = runtime.portfolio_lane.list_portfolio_cycles()
    assert any(
        c.strategy_id == "SP2_DEFENSIVE_RB5_R1B_3M"
        and c.bar_cutoff_ms == DEV_SLOT_0_MS + 2 * ONE_HOUR_MS
        for c in cycles_after_def2
    )


def test_f2_cli_main_v2_feed_decoupled_from_legacy_p(tmp_path: Path, monkeypatch) -> None:
    """pilot1_feed.main(--feed-version v2) constructs V4 worker+runtime with zero legacy P."""
    def_m, _, _ = _write_v4_strategy(
        tmp_path / "strats" / "def",
        strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
        plugin_filename="def_plugin.py",
        weights={"ETHUSDT": "0.20"},
        governance_ceiling="ELIGIBLE_ALLOWED",
    )
    state_root = tmp_path / "cli_v2_state"
    _write_active_registry(state_root, primary_manifest=def_m, shadow_manifests=[def_m])

    clock = _FakeClock(wall_ms=DEV_SLOT_0_MS + 30_000)
    info = build_offline_exchange_info_fixtures()["standard_core3_proxy"]
    for row in info["symbols"]:
        row["status"] = "TRADING"

    def venue_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.scheme == "https" and request.url.host == HOST
        route = request.url.path
        params = dict(request.url.params)
        if route == TIME:
            return httpx.Response(200, json={"serverTime": clock.wall_ms})
        if route == INSTRUMENTS:
            return httpx.Response(200, json=info)
        if route == FUNDING:
            return httpx.Response(200, json=[])
        if route == MARK:
            px = {"BTCUSDT": "50000", "ETHUSDT": "2000", "SOLUSDT": "100"}[params["symbol"]]
            return httpx.Response(
                200, json={"symbol": params["symbol"], "markPrice": px, "time": clock.wall_ms}
            )
        if route in (KLINES, PREMIUM_KLINES):
            interval = params["interval"]
            width = INTERVALS[interval]
            start = int(params["startTime"])
            end = int(params["endTime"])
            sym = params["symbol"]
            px = {"BTCUSDT": "50000", "ETHUSDT": "2000", "SOLUSDT": "100"}[sym]
            rows = []
            for opened in range(start, end + width, width):
                if route == PREMIUM_KLINES:
                    rows.append([opened, "0.0001", "0.0002", "0.0000", "0.0001", "0", opened + width - 1])
                else:
                    rows.append(
                        [opened, px, px, px, px, "100", opened + width - 1, "100000", 50, "50"]
                    )
            return httpx.Response(200, json=rows)
        raise AssertionError(f"unexpected route {route}")

    # Use small warmup_hours on MarketFeedV2 so this offline CLI test stays fast (< 1s).
    orig_create = pilot1_feed.create_pilot_feed

    def fast_v2_feed(feed_version: str = "v1", **kwargs):
        if feed_version == "v2":
            kwargs.setdefault("warmup_hours", 2)
            kwargs["include_4h"] = False
            kwargs.setdefault("strict_s2", False)
        return orig_create(feed_version, **kwargs)

    monkeypatch.setattr(pilot1_feed, "create_pilot_feed", fast_v2_feed)

    pilot1_feed.main(
        [
            "--state-root",
            str(state_root),
            "--trade-mode",
            "SIMULATION",
            "--feed-version",
            "v2",
            "--once",
        ],
        transport=httpx.MockTransport(venue_handler),
        clock=clock.now,
        sampler=clock.sample,
        sleep=lambda _: None,
    )

    store = TerminalStore(Config(state_root, trade_mode="SIMULATION").terminal_db)
    telem = store.read_burnin_telemetry()
    assert telem is not None
    assert telem["last_slot_ms"] == DEV_SLOT_0_MS
    assert telem["consecutive_errors"] == 0
    assert telem["live_slot_count"] == 1


# ===========================================================================
# F3 Worker Side (P1): HOLD Denylist, Manifest-Plugin Binding & Bound Ceiling
# ===========================================================================


@pytest.mark.parametrize("hold_id", sorted(HOLD_STRATEGY_IDS))
def test_f3_worker_rejects_hold_strategy_ids_in_all_paths(tmp_path: Path, hold_id: str) -> None:
    """HOLD_STRATEGY_IDS are rejected fail-closed at loader, worker, runtime, and command paths."""
    m_path, p_path, manifest = _write_v4_strategy(
        tmp_path / "hold" / hold_id,
        strategy_id=hold_id,
        plugin_filename="hold_plugin.py",
        weights={"ETHUSDT": "0.10"},
        governance_ceiling="ELIGIBLE_ALLOWED",
    )
    cfg = Config(tmp_path / "state" / hold_id, trade_mode="SIMULATION")

    # 1. File path rejected at worker init via ManifestLoader + worker defense-in-depth.
    with pytest.raises(ManifestLoadError, match="STRATEGY_ON_HOLD"):
        ExecutionWorker(cfg, primary_manifest=m_path)

    # 2. Pre-built LoadedPortfolioPlugin bypassing ManifestLoader STILL rejected by worker!
    fake_plugin = types.SimpleNamespace(manifest_v2=manifest)
    forged_loaded = LoadedPortfolioPlugin(
        manifest=manifest,
        plugin=fake_plugin,  # type: ignore[arg-type]
        artifact_path=p_path,
        verified_spec_sha256=manifest.spec_sha256,
        verified_artifact_sha256=manifest.artifact_sha256,
        manifest_path=m_path,
        observation_mode="SIMULATION",
    )
    with pytest.raises(ManifestLoadError, match="STRATEGY_ON_HOLD"):
        ExecutionWorker(cfg, primary_manifest=forged_loaded)

    # 3. Pre-built ManifestRegistry (both as primary and as shadow) rejected by worker & runtime!
    reg_primary = ManifestRegistry(primary=forged_loaded, shadow=(forged_loaded,))
    with pytest.raises(ManifestLoadError, match="STRATEGY_ON_HOLD"):
        ExecutionWorker(cfg, manifest_config=reg_primary)
    reg_shadow_only = ManifestRegistry(primary=None, shadow=(forged_loaded,))
    with pytest.raises(ManifestLoadError, match="STRATEGY_ON_HOLD"):
        ExecutionWorker(cfg, manifest_config=reg_shadow_only)
    with pytest.raises(ManifestLoadError, match="STRATEGY_ON_HOLD"):
        PilotRuntime(cfg, manifest_config=reg_shadow_only)

    # 4. Commands and pending opportunities targeting a HOLD strategy are rejected!
    plain_worker = ExecutionWorker(cfg, now=lambda: DEV_SLOT_0_MS)
    cmd_res = plain_worker.execute_command(
        command_id="hold-cmd-1",
        idempotency_key=f"hold-cmd-{hold_id}",
        command_type="CONFIRM",
        payload={
            "strategy_id": hold_id,
            "symbol": "ETHUSDT",
            "side": "BUY",
            "entry_price": "2000",
            "stop_price": "1800",
            "confirm": True,
        },
    )
    assert cmd_res["accepted"] is False
    assert cmd_res["reason"] == "STRATEGY_ON_HOLD"

    with pytest.raises(ManifestLoadError, match="STRATEGY_ON_HOLD"):
        plain_worker.register_pending_opportunity(
            action_id=f"act-{hold_id}",
            episode_id=f"{hold_id}:ETHUSDT:{DEV_SLOT_0_MS}",
            revision=1,
            symbol="ETHUSDT",
            direction="LONG",
            expires_ms=DEV_SLOT_0_MS + ONE_HOUR_MS,
            detail={"strategy_id": hold_id},
        )


def test_f3_worker_enforces_manifest_plugin_equality_and_bound_governance_ceiling(
    tmp_path: Path,
) -> None:
    """Worker rejects forged outer governance_ceiling / mismatched policy fields fail-closed."""
    sh_path, sh_plugin_path, sh_manifest = _write_v4_strategy(
        tmp_path / "shonly",
        strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
        plugin_filename="sh_plugin.py",
        weights={"ETHUSDT": "0.20"},
        governance_ceiling="SHADOW_ONLY",
    )
    loaded_sh = ManifestLoader().load(sh_path)
    cfg = Config(tmp_path / "state", trade_mode="SIMULATION")

    # 1. Valid SHADOW_ONLY plugin is blocked from Layer 3 primary execution...
    with pytest.raises(ShadowIsolationError, match="SHADOW_ONLY_BLOCKED_FROM_LAYER3"):
        ExecutionWorker(cfg, primary_manifest=loaded_sh)

    # ...but permitted in a shadow-only registry (primary=None).
    shadow_only_reg = ManifestRegistry(primary=None, shadow=(loaded_sh,))
    shadow_worker = ExecutionWorker(cfg, manifest_config=shadow_only_reg)
    assert shadow_worker.portfolio_enabled is False
    assert shadow_worker.manifest_registry is shadow_only_reg

    # 2. Forged outer manifest promoting SHADOW_ONLY -> ELIGIBLE_ALLOWED while plugin stays SHADOW_ONLY.
    forged_outer_ceiling = CandidateManifestV2.build(
        strategy_id=sh_manifest.strategy_id,
        strategy_version=sh_manifest.strategy_version,
        plugin_module=sh_manifest.plugin_module,
        plugin_class=sh_manifest.plugin_class,
        symbols=sh_manifest.symbols,
        primary_cadence=sh_manifest.primary_cadence,
        active_cadence=sh_manifest.active_cadence,
        warmup_bars=dict(sh_manifest.warmup_bars),
        required_s2_series=sh_manifest.required_s2_series,
        s2_max_staleness_ms=sh_manifest.s2_max_staleness_ms,
        parameters=dict(sh_manifest.parameters),
        execution_profile=sh_manifest.execution_profile,
        catastrophe_stop=sh_manifest.catastrophe_stop,
        governance_ceiling="ELIGIBLE_ALLOWED",
        artifact_sha256=sh_manifest.artifact_sha256,
        data_pins=dict(sh_manifest.data_pins),
    )
    forged_loaded_ceiling = LoadedPortfolioPlugin(
        manifest=forged_outer_ceiling,
        plugin=loaded_sh.plugin,  # bound plugin still has SHADOW_ONLY!
        artifact_path=sh_plugin_path,
        verified_spec_sha256=forged_outer_ceiling.spec_sha256,
        verified_artifact_sha256=forged_outer_ceiling.artifact_sha256,
        manifest_path=sh_path,
        observation_mode="SIMULATION",
    )
    with pytest.raises(ManifestLoadError, match="PLUGIN_MANIFEST_MISMATCH"):
        ExecutionWorker(cfg, primary_manifest=forged_loaded_ceiling)
    with pytest.raises(ManifestLoadError, match="PLUGIN_MANIFEST_MISMATCH"):
        ExecutionWorker(cfg, manifest_config=ManifestRegistry(primary=forged_loaded_ceiling))
    with pytest.raises(ManifestLoadError, match="PLUGIN_MANIFEST_MISMATCH"):
        PilotRuntime(cfg, manifest_config=ManifestRegistry(primary=forged_loaded_ceiling))

    # 3. Forged outer data_pins / s2_max_staleness_ms mismatching plugin.manifest_v2 is rejected!
    el_path, el_plugin_path, el_manifest = _write_v4_strategy(
        tmp_path / "elig",
        strategy_id="SP2_BALANCED_RB5_R1B_3M",
        plugin_filename="el_plugin.py",
        weights={"ETHUSDT": "0.20"},
        governance_ceiling="ELIGIBLE_ALLOWED",
    )
    loaded_el = ManifestLoader().load(el_path)
    altered_stale = CandidateManifestV2.build(
        strategy_id=el_manifest.strategy_id,
        strategy_version=el_manifest.strategy_version,
        plugin_module=el_manifest.plugin_module,
        plugin_class=el_manifest.plugin_class,
        symbols=el_manifest.symbols,
        primary_cadence=el_manifest.primary_cadence,
        active_cadence=el_manifest.active_cadence,
        warmup_bars=dict(el_manifest.warmup_bars),
        required_s2_series=el_manifest.required_s2_series,
        s2_max_staleness_ms=121 * ONE_HOUR_MS,
        parameters=dict(el_manifest.parameters),
        execution_profile=el_manifest.execution_profile,
        catastrophe_stop=el_manifest.catastrophe_stop,
        governance_ceiling="ELIGIBLE_ALLOWED",
        artifact_sha256=el_manifest.artifact_sha256,
        data_pins={"dev_manifest_sha256": "0" * 64},
    )
    forged_loaded_policy = LoadedPortfolioPlugin(
        manifest=altered_stale,
        plugin=loaded_el.plugin,
        artifact_path=el_plugin_path,
        verified_spec_sha256=altered_stale.spec_sha256,
        verified_artifact_sha256=altered_stale.artifact_sha256,
        manifest_path=el_path,
        observation_mode="SIMULATION",
    )
    with pytest.raises(ManifestLoadError, match="PLUGIN_MANIFEST_MISMATCH"):
        ExecutionWorker(cfg, primary_manifest=forged_loaded_policy)


# ===========================================================================
# F5 Worker Side (P1): Honest Partial-Fill Exit & Missing-Filter Flatten
# ===========================================================================


class _PartialFlattenVenue(SimulatedTakerVenue):
    """Venue that half-fills FLATTEN/EXIT orders and keeps them ACKNOWLEDGED/open."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.partial_exits_enabled = False

    def submit_order(self, request, **kwargs) -> VenueOrderResult:
        if (
            self.partial_exits_enabled
            and request.intent_kind in (IntentKind.EXIT, IntentKind.FLATTEN)
        ):
            half_req = dataclasses.replace(request, qty=request.qty / Decimal("2"))
            res = super().submit_order(half_req, **kwargs)
            return dataclasses.replace(res, order_state=OrderState.ACKNOWLEDGED)
        return super().submit_order(request, **kwargs)


def test_f5_worker_partial_fill_flatten_reports_incomplete_and_remaining_qty(
    tmp_path: Path,
) -> None:
    """Half-filled 40 -> 20 SOL flatten MUST report FLATTEN_INCOMPLETE/PARTIAL_EXIT, NEVER FLATTENED."""
    sol_m, _, _ = _write_v4_strategy(
        tmp_path / "strats" / "sol40",
        strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
        plugin_filename="sol40.py",
        weights={"SOLUSDT": "0.40"},
        governance_ceiling="ELIGIBLE_ALLOWED",
    )
    cfg = Config(tmp_path / "state_partial", trade_mode="SIMULATION")
    clock = [DEV_SLOT_0_MS]
    marks = {"BTCUSDT": Decimal("50000"), "ETHUSDT": Decimal("2000"), "SOLUSDT": Decimal("100")}

    worker = ExecutionWorker(
        cfg,
        now=lambda: clock[0],
        initial_cash=Decimal("10000"),
        primary_manifest=sol_m,
        filter_resolver=lambda s, _t: PINNED_PROXY_TERMINAL_FILTERS[s],
        rebalance_impact_bps=Decimal("0"),
    )
    assert worker.rebalancer is not None
    venue = _PartialFlattenVenue(initial_cash=Decimal("10000"), impact_bps=Decimal("0"))
    worker.rebalancer.venue = venue

    # Open exactly 40 SOL (0.40 * 10,000 / 100 = 40 SOL).
    worker.run_portfolio_cycle(_make_v4_frame(clock[0], marks, tag="1"), marks=marks)
    assert worker.engine.positions["SOLUSDT"] == Decimal("40")
    assert worker.engine.total_uncovered_protection_qty() == ZERO

    # Enable half-fill on FLATTEN and attempt FLATTEN_REDUCE_ONLY command.
    venue.partial_exits_enabled = True
    clock[0] += ONE_HOUR_MS
    res = worker.execute_command(
        command_id="cmd-partial-flat",
        idempotency_key="cmd-partial-flat-1",
        command_type="FLATTEN_REDUCE_ONLY",
        payload={"confirm": True},
    )

    assert res["accepted"] is False
    assert res["all_flattened"] is False
    assert res["status"] == "FLATTEN_INCOMPLETE"
    assert res["flattened_positions"] == 0
    assert res["flattened_symbols"] == []
    assert res["outstanding_positions"] == {"SOLUSDT": "20"}
    assert res["remaining_qty"] == {"SOLUSDT": "20"}
    assert res["partial_exits"] == {"SOLUSDT": "20"}
    assert "PARTIAL_EXIT" in res["fault_codes"]
    assert "FLATTEN_INCOMPLETE" in res["fault_codes"]
    assert len(res["pending_exit_orders"]) >= 1
    assert worker.engine.positions["SOLUSDT"] == Decimal("20")
    # Residual 20 SOL MUST remain protected!
    assert worker.engine.total_uncovered_protection_qty() == ZERO


def test_f5_worker_missing_filter_flatten_reports_blocked_and_outstanding(
    tmp_path: Path,
) -> None:
    """Missing BTC filter during zero-target & FLATTEN_REDUCE_ONLY reports FILTER_UNAVAILABLE_EXIT_BLOCKED."""
    btc_m, _, _ = _write_v4_strategy(
        tmp_path / "strats" / "btc_short",
        strategy_id="SP2_BALANCED_RB5_R1B_3M",
        plugin_filename="btc_short.py",
        weights={"BTCUSDT": "-0.40"},
        governance_ceiling="ELIGIBLE_ALLOWED",
    )
    cfg = Config(tmp_path / "state_missing_flt", trade_mode="SIMULATION")
    clock = [DEV_SLOT_0_MS]
    marks = {"BTCUSDT": Decimal("50000"), "ETHUSDT": Decimal("2000"), "SOLUSDT": Decimal("100")}
    btc_filter_available = [True]

    def flt(sym: str, _t: int):
        if sym == "BTCUSDT" and not btc_filter_available[0]:
            return None
        return PINNED_PROXY_TERMINAL_FILTERS[sym]

    worker = ExecutionWorker(
        cfg,
        now=lambda: clock[0],
        initial_cash=Decimal("10000"),
        primary_manifest=btc_m,
        filter_resolver=flt,
        rebalance_impact_bps=Decimal("0"),
    )
    assert worker.rebalancer is not None

    # Open BTC short (-0.08 BTC at $50,000).
    worker.run_portfolio_cycle(_make_v4_frame(clock[0], marks, tag="1"), marks=marks)
    btc_pos = worker.engine.positions["BTCUSDT"]
    assert btc_pos < ZERO
    assert worker.engine.total_uncovered_protection_qty() == ZERO

    # Drop BTC filter and invoke FLATTEN_REDUCE_ONLY -> MUST NOT silently skip or report FLATTENED!
    btc_filter_available[0] = False
    clock[0] += ONE_HOUR_MS
    blocked_res = worker.execute_command(
        command_id="cmd-blocked-flat",
        idempotency_key="cmd-blocked-flat-1",
        command_type="FLATTEN_REDUCE_ONLY",
        payload={"confirm": True},
    )
    assert blocked_res["accepted"] is False
    assert blocked_res["all_flattened"] is False
    assert blocked_res["status"] == "FILTER_UNAVAILABLE_EXIT_BLOCKED"
    assert blocked_res["flattened_positions"] == 0
    assert blocked_res["flattened_symbols"] == []
    assert blocked_res["blocked_symbols"] == {"BTCUSDT": "FILTER_UNAVAILABLE_EXIT_BLOCKED"}
    assert "FILTER_UNAVAILABLE_EXIT_BLOCKED" in blocked_res["fault_codes"]
    assert Decimal(blocked_res["outstanding_positions"]["BTCUSDT"]) == btc_pos
    assert Decimal(blocked_res["remaining_qty"]["BTCUSDT"]) == abs(btc_pos)
    # BTC short and its protective stop stay intact!
    assert worker.engine.positions["BTCUSDT"] == btc_pos
    assert worker.engine.total_uncovered_protection_qty() == ZERO

    # Restore filter -> subsequent FLATTEN_REDUCE_ONLY succeeds honestly!
    btc_filter_available[0] = True
    clock[0] += ONE_HOUR_MS
    ok_res = worker.execute_command(
        command_id="cmd-ok-flat",
        idempotency_key="cmd-ok-flat-2",
        command_type="FLATTEN_REDUCE_ONLY",
        payload={"confirm": True},
    )
    assert ok_res["accepted"] is True
    assert ok_res["all_flattened"] is True
    assert ok_res["status"] == "FLATTENED"
    assert ok_res["flattened_positions"] == 1
    assert ok_res["flattened_symbols"] == ["BTCUSDT"]
    assert ok_res["outstanding_positions"] == {}
    assert ok_res["remaining_qty"] == {}
    assert worker.engine.positions.get("BTCUSDT", ZERO) == ZERO


def test_f5_fixture_worker_missing_filter_flatten_honest(tmp_path: Path) -> None:
    """Fixture-mode ExecutionWorker also fails honestly when a symbol filter is unavailable."""
    cfg = Config(tmp_path / "state_fixture_f5", trade_mode="SIMULATION")
    worker = ExecutionWorker(cfg, now=lambda: DEV_SLOT_0_MS, initial_cash=Decimal("10000"))

    confirm = worker.execute_command(
        command_id="fix-open",
        idempotency_key="fix-open-1",
        command_type="CONFIRM",
        payload={
            "confirm": True,
            "symbol": "BTCUSDT",
            "side": "BUY",
            "order_type": "LIMIT",
            "entry_price": "65000",
            "stop_price": "63000",
            "current_price": "65000",
            "leverage": "3",
            "margin_mode": "ISOLATED",
            "strategy_id": "B2_TREND_SETUP_V1",
            "requested_risk_fraction": "0.005",
            "simulate_fill": True,
        },
    )
    assert confirm["accepted"] is True
    assert worker.engine.positions["BTCUSDT"] > ZERO

    # Remove BTC filter before flatten -> MUST report FILTER_UNAVAILABLE_EXIT_BLOCKED!
    worker.filters.pop("BTCUSDT")
    res = worker.execute_command(
        command_id="fix-flat",
        idempotency_key="fix-flat-1",
        command_type="FLATTEN_REDUCE_ONLY",
        payload={"confirm": True},
    )
    assert res["accepted"] is False
    assert res["all_flattened"] is False
    assert res["status"] == "FILTER_UNAVAILABLE_EXIT_BLOCKED"
    assert res["blocked_symbols"] == {"BTCUSDT": "FILTER_UNAVAILABLE_EXIT_BLOCKED"}
    assert "BTCUSDT" in res["outstanding_positions"]
    assert res["flattened_positions"] == 0
