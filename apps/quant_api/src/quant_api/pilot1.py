"""Manifest-driven strategy runtime and multi-tier Shadow lanes (with legacy R2.2 fallback)."""

from __future__ import annotations

import hashlib
import sqlite3
from decimal import Decimal
from pathlib import Path

from quant_core.execution_kernel import (
    ExecutionDisabledError,
    IntentKind,
    ObservedAccountSnapshot,
    ObservedOrderSnapshot,
    OrderState,
    OrderType,
)
from quant_core.manifest_loader import (
    DEFAULT_SHADOW_CAPITAL_TIERS,
    HOLD_STRATEGY_IDS,
    LoadedPortfolioPlugin,
    ManifestLoader,
    ManifestLoadError,
    ManifestRegistry,
)
from quant_core.pilot1 import PILOT_STRATEGIES, PRIMARY, THRESHOLDS, PilotStrategy, thresholds_at
from quant_core.portfolio_rebalancer import REBALANCER_CHECKPOINT_KIND
from quant_core.portfolio_v2 import CandidateManifestV2
from quant_core.shadow_v2 import (
    SHADOW_OBSERVATION_MODE,
    PortfolioShadowLaneV2,
    ShadowLaneV2,
)
from quant_core.strategy_contracts import StrategyContractError
from quant_core.strategy_v2 import format_canonical_decimal

from .execution_store import ExecutionReader

ACTIVE_MANIFESTS_RELPATH = Path("manifests/active_manifests.json")


def _file_sha256(path: Path | None) -> str | None:
    if path is None or not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _validate_runtime_plugin(loaded: LoadedPortfolioPlugin) -> None:
    if not isinstance(loaded, LoadedPortfolioPlugin):
        raise ManifestLoadError("INVALID_LOADED_PORTFOLIO_PLUGIN", type(loaded).__name__)
    if loaded.strategy_id in HOLD_STRATEGY_IDS or loaded.manifest.strategy_id in HOLD_STRATEGY_IDS:
        raise ManifestLoadError("STRATEGY_ON_HOLD", loaded.strategy_id)
    bound = getattr(loaded.plugin, "manifest_v2", None)
    if not isinstance(bound, CandidateManifestV2):
        raise ManifestLoadError("INVALID_PLUGIN_MANIFEST_ATTR", type(bound).__name__)
    if bound.strategy_id in HOLD_STRATEGY_IDS:
        raise ManifestLoadError("STRATEGY_ON_HOLD", bound.strategy_id)
    if (
        loaded.manifest != bound
        or loaded.verified_spec_sha256 != bound.spec_sha256
        or loaded.verified_artifact_sha256 != bound.artifact_sha256
    ):
        raise ManifestLoadError(
            "PLUGIN_MANIFEST_MISMATCH",
            f"outer={loaded.manifest.strategy_id}@{loaded.manifest.spec_sha256[:12]} "
            f"!= bound={bound.strategy_id}@{bound.spec_sha256[:12]}",
        )


def _validate_runtime_registry(registry: ManifestRegistry | None) -> ManifestRegistry | None:
    if registry is None:
        return None
    for item in registry.shadow:
        _validate_runtime_plugin(item)
    if registry.primary is not None:
        _validate_runtime_plugin(registry.primary)
    return registry


def resolve_manifest_registry(
    config,
    manifest_config=None,
    *,
    loader: ManifestLoader | None = None,
) -> ManifestRegistry | None:
    """Resolve active V4 CandidateManifestV2 registry from explicit config or state_root."""
    ml = loader or ManifestLoader()
    if manifest_config is not None:
        return ml.load_registry(manifest_config)
    candidate_path = config.state_root / ACTIVE_MANIFESTS_RELPATH
    if candidate_path.is_file():
        return ml.load_registry(candidate_path)
    return None


def portfolio_shadow_lane(
    config,
    registry: ManifestRegistry,
    *,
    filter_resolver=None,
    shadow_tiers_usdt=None,
) -> PortfolioShadowLaneV2:
    """Create a multi-tier PortfolioShadowLaneV2 registered from verified manifests."""
    tiers = tuple(shadow_tiers_usdt) if shadow_tiers_usdt is not None else registry.shadow_tiers_usdt
    lane = PortfolioShadowLaneV2(
        config.domain("prospective_scorecard"),
        capital_tiers_usdt=tiers,
        filter_resolver=filter_resolver,
    )
    for loaded in registry.shadow:
        lane.register(loaded)
    return lane


class PilotRuntime:
    """Manifest-driven runtime driving multi-tier Shadow lanes + optional isolated worker.

    When V4 manifests are configured (via manifest_config, worker.manifest_registry, or
    <state_root>/manifests/active_manifests.json), all strategies are loaded dynamically via
    ManifestLoader with zero hardcoded PILOT_PRIMARY coupling. When no V4 manifests are
    configured, falls back cleanly to legacy R2.2 fixtures for backward-compatible tests.
    """

    def __init__(
        self,
        config,
        worker=None,
        *,
        filter_resolver=None,
        manifest_config=None,
        shadow_tiers_usdt=None,
    ):
        self.config = config
        self.worker = worker
        self.lanes = None
        self.portfolio_lane: PortfolioShadowLaneV2 | None = None
        self.filter_resolver = filter_resolver
        self.shadow_tiers_usdt = shadow_tiers_usdt
        self._explicit_manifest_config = manifest_config
        self._manifest_config_path: Path | None = None
        self._manifest_config_sha256: str | None = None
        self.manifest_registry: ManifestRegistry | None = _validate_runtime_registry(
            self._resolve_registry(manifest_config)
        )
        self._record_manifest_config_digest(manifest_config, self.manifest_registry)
        self._assert_worker_runtime_identity_coherent(self.manifest_registry)

    def _record_manifest_config_digest(
        self,
        manifest_config,
        registry: ManifestRegistry | None,
    ) -> None:
        path: Path | None = None
        if registry is not None and registry.config_path is not None:
            path = Path(registry.config_path).resolve()
        elif isinstance(manifest_config, Path):
            path = manifest_config.resolve()
        elif isinstance(manifest_config, str) and not manifest_config.strip().startswith("{"):
            path = Path(manifest_config).resolve()
        elif manifest_config is None:
            candidate = self.config.state_root / ACTIVE_MANIFESTS_RELPATH
            if candidate.is_file():
                path = candidate.resolve()
        self._manifest_config_path = path
        self._manifest_config_sha256 = _file_sha256(path)

    def _assert_worker_runtime_identity_coherent(
        self, registry: ManifestRegistry | None
    ) -> None:
        if self.worker is None:
            return
        if registry is not None and getattr(self.worker, "pilot_enabled", False):
            raise ExecutionDisabledError("CONFLICTING_LEGACY_PILOT_AND_V4_MANIFEST")
        if (
            registry is not None
            and registry.primary is not None
            and getattr(self.worker, "portfolio_enabled", False)
            and getattr(self.worker, "loaded_primary", None) is not None
        ):
            wp = self.worker.loaded_primary
            rp = registry.primary
            if (
                wp.strategy_id != rp.strategy_id
                or wp.spec_sha256 != rp.spec_sha256
                or wp.artifact_sha256 != rp.artifact_sha256
            ):
                raise StrategyContractError(
                    "RUNTIME_WORKER_MANIFEST_MISMATCH",
                    f"worker={wp.strategy_id}@{wp.spec_sha256[:12]} "
                    f"!= runtime={rp.strategy_id}@{rp.spec_sha256[:12]}",
                )

    def has_manifest_config_changed(self) -> bool:
        """Detect config-only manifest file updates on disk for burn-in hot-swap."""
        path = self._manifest_config_path
        if path is None and self._explicit_manifest_config is None:
            candidate = self.config.state_root / ACTIVE_MANIFESTS_RELPATH
            return bool(candidate.is_file())
        if path is None or not path.is_file():
            return False
        return _file_sha256(path) != self._manifest_config_sha256

    def _resolve_registry(self, manifest_config=None) -> ManifestRegistry | None:
        if manifest_config is not None:
            return resolve_manifest_registry(self.config, manifest_config)
        worker_reg = getattr(self.worker, "manifest_registry", None)
        if worker_reg is not None:
            return worker_reg
        worker_primary = getattr(self.worker, "loaded_primary", None)
        if worker_primary is not None:
            tiers = (
                tuple(self.shadow_tiers_usdt)
                if self.shadow_tiers_usdt is not None
                else DEFAULT_SHADOW_CAPITAL_TIERS
            )
            return ManifestRegistry(
                primary=worker_primary,
                shadow=(
                    LoadedPortfolioPlugin(
                        manifest=worker_primary.manifest,
                        plugin=worker_primary.plugin,
                        artifact_path=worker_primary.artifact_path,
                        verified_spec_sha256=worker_primary.verified_spec_sha256,
                        verified_artifact_sha256=worker_primary.verified_artifact_sha256,
                        manifest_path=worker_primary.manifest_path,
                        observation_mode=SHADOW_OBSERVATION_MODE,
                    ),
                ),
                shadow_tiers_usdt=tiers,
            )
        return resolve_manifest_registry(self.config)

    def reload_shadow_only(self, manifest_config=None) -> ManifestRegistry | None:
        """Refresh ONLY the shadow horse-race lane without hot-reloading active execution roster."""
        source = manifest_config if manifest_config is not None else self._explicit_manifest_config
        new_registry = _validate_runtime_registry(
            resolve_manifest_registry(self.config, source)
        )
        prev_primary = self.manifest_registry.primary if self.manifest_registry is not None else None
        if new_registry is not None:
            merged = ManifestRegistry(
                primary=prev_primary,
                shadow=new_registry.shadow,
                shadow_tiers_usdt=new_registry.shadow_tiers_usdt,
                config_path=new_registry.config_path,
                metadata=new_registry.metadata,
            )
            self.manifest_registry = merged
        self.portfolio_lane = None
        self._record_manifest_config_digest(source, self.manifest_registry)
        return self.manifest_registry

    def reload_manifests(self, manifest_config=None) -> ManifestRegistry | None:
        """Hot-swap BOTH execution worker and shadow lane atomically ONLY when flat."""
        if self.worker is not None and getattr(self.worker, "pilot_enabled", False):
            raise ExecutionDisabledError("CONFLICTING_LEGACY_PILOT_AND_V4_MANIFEST")
        source = manifest_config if manifest_config is not None else self._explicit_manifest_config
        new_registry = _validate_runtime_registry(
            resolve_manifest_registry(self.config, source)
        )
        # Switch execution worker FIRST so non-flat rejection leaves BOTH worker and shadow unchanged!
        if self.worker is not None and hasattr(self.worker, "reload_manifests"):
            self.worker.reload_manifests(new_registry)
        self.manifest_registry = new_registry
        self.portfolio_lane = None
        if manifest_config is not None:
            self._explicit_manifest_config = manifest_config
        self._record_manifest_config_digest(source, new_registry)
        self._assert_worker_runtime_identity_coherent(new_registry)
        return self.manifest_registry

    @property
    def uses_v4_manifests(self) -> bool:
        return self.manifest_registry is not None or bool(
            self.worker is not None and getattr(self.worker, "portfolio_enabled", False)
        )

    def run_cycle(self, frame, *, shadow_positions=None, marks=None, funding=(), atr_24h=None):
        if self.uses_v4_manifests:
            if self.worker is not None and getattr(self.worker, "pilot_enabled", False):
                raise ExecutionDisabledError("CONFLICTING_LEGACY_PILOT_AND_V4_MANIFEST")
            worker_port = self.worker is not None and getattr(
                self.worker, "portfolio_enabled", False
            )
            if worker_port and (
                self.config.trade_mode != "SIMULATION" or self.worker.config != self.config
            ):
                raise ValueError("PILOT_RUNTIME_CONFIG_MISMATCH")
            registry = self.manifest_registry or self._resolve_registry()
            self._assert_worker_runtime_identity_coherent(registry)
            observations = {}
            if registry is not None and registry.shadow:
                if self.portfolio_lane is None:
                    self.portfolio_lane = portfolio_shadow_lane(
                        self.config,
                        registry,
                        filter_resolver=self.filter_resolver,
                        shadow_tiers_usdt=self.shadow_tiers_usdt,
                    )
                records = self.portfolio_lane.run_cycle(
                    frame,
                    marks=marks,
                    atr_24h=atr_24h,
                    funding=funding,
                )
                observations = {rec.strategy_id: rec for rec in records}
            # Hard isolation: no shadow decision or observation is ever passed to the worker.
            if worker_port:
                self.worker.run_portfolio_cycle(
                    frame,
                    marks=marks,
                    atr_24h=atr_24h,
                    funding=funding,
                )
            return observations

        # Legacy R2.2 fallback path (preserved strictly for backward-compatible test fixtures).
        if self.worker is not None and self.worker.pilot_enabled:
            if self.config.trade_mode != "SIMULATION" or self.worker.config != self.config:
                raise ValueError("PILOT_RUNTIME_CONFIG_MISMATCH")
            if marks is None:
                raise ValueError("MISSING_PILOT_MARKS")
        if self.lanes is None:
            self.lanes = shadow_lanes(self.config, self.filter_resolver)
        positions = shadow_positions or {}
        observations = {
            name: lane.run_cycle(frame, positions=positions.get(name))
            for name, lane in self.lanes.items()
        }
        # No shadow decision or observation is a worker input.
        if self.worker is not None and self.worker.pilot_enabled:
            self.worker.run_pilot_cycle(frame, marks, funding)
        return observations


def shadow_lanes(config, filter_resolver=None):
    """Legacy R2.2 ShadowLaneV2 builder retained for backward-compatible tests."""
    lanes = {}
    for name, plugin in PILOT_STRATEGIES.items():
        lane = ShadowLaneV2(config.domain("prospective_scorecard"))
        lane.register(plugin if filter_resolver is None else PilotStrategy(name, filter_resolver))
        lanes[name] = lane
    return lanes


def manifest(name, mode, now_ms):
    """Legacy R2.2 manifest descriptor retained for backward-compatible tests."""
    plugin = PILOT_STRATEGIES[name]
    spec = plugin.spec_v2
    return {
        "strategy_id": name,
        "strategy_version": spec.version,
        "spec_sha256": plugin.digest,
        "artifact_sha256": THRESHOLDS.artifact_sha256,
        "observation_mode": mode,
        "governance_ceiling": spec.governance_ceiling,
        "paper": plugin.paper,
        "exit_policy": {
            a: dict(policy, params=dict(policy["params"]))
            for a, policy in spec.parameters["exit_map"].items()
        },
        "filter_meta": {"threshold_regime": thresholds_at(now_ms)[0]},
        "batch_sync_count": 0,
    }


def _v4_manifest_entry(
    loaded: LoadedPortfolioPlugin,
    mode: str,
    *,
    tiers: tuple[Decimal, ...],
) -> dict:
    m = loaded.manifest
    return {
        "abi_version": m.abi_version,
        "strategy_id": m.strategy_id,
        "strategy_version": m.strategy_version,
        "spec_sha256": m.spec_sha256,
        "artifact_sha256": m.artifact_sha256,
        "observation_mode": mode,
        "governance_ceiling": m.governance_ceiling,
        "paper": mode == "SIMULATION",
        "symbols": list(m.symbols),
        "primary_cadence": m.primary_cadence,
        "active_cadence": m.active_cadence,
        "execution_profile": m.execution_profile.to_canonical_dict(),
        "catastrophe_stop": m.catastrophe_stop.to_canonical_dict(),
        "shadow_tiers_usdt": [format_canonical_decimal(t) for t in tiers],
        "exit_policy": {
            "policy_kind": "CATASTROPHE_ALGO_SL_V4",
            "has_fixed_tp": False,
            "hard_stop_required": True,
            "params": m.catastrophe_stop.to_canonical_dict(),
        },
        "filter_meta": {
            "rounding_mode": m.execution_profile.rounding_mode,
            "min_notional_buffer": format_canonical_decimal(
                m.execution_profile.min_notional_buffer
            ),
            "max_gross_leverage": format_canonical_decimal(
                m.execution_profile.max_gross_leverage
            ),
            "max_leg_leverage": format_canonical_decimal(
                m.execution_profile.max_leg_leverage
            ),
        },
        "batch_sync_count": 0,
    }


def _v4_checkpoint_manifest_entry(saved: dict) -> dict:
    m = saved.get("manifest") or {}
    exec_prof = m.get("execution_profile") or {}
    cat_stop = m.get("catastrophe_stop") or {}
    return {
        "abi_version": m.get("abi_version", "V4.0"),
        "strategy_id": saved["strategy_id"],
        "strategy_version": saved["strategy_version"],
        "spec_sha256": saved["spec_sha256"],
        "artifact_sha256": saved["artifact_sha256"],
        "observation_mode": "SIMULATION",
        "governance_ceiling": m.get("governance_ceiling", "ELIGIBLE_ALLOWED"),
        "paper": True,
        "symbols": list(m.get("symbols") or ()),
        "primary_cadence": m.get("primary_cadence", "1h"),
        "active_cadence": m.get("active_cadence", "5m"),
        "execution_profile": exec_prof,
        "catastrophe_stop": cat_stop,
        "exit_policy": {
            "policy_kind": "CATASTROPHE_ALGO_SL_V4",
            "has_fixed_tp": False,
            "hard_stop_required": True,
            "params": cat_stop,
        },
        "filter_meta": {
            "rounding_mode": exec_prof.get("rounding_mode", "ROUND_FLOOR"),
            "min_notional_buffer": exec_prof.get("min_notional_buffer", "1.02"),
            "max_gross_leverage": exec_prof.get("max_gross_leverage", "1.85"),
            "max_leg_leverage": exec_prof.get("max_leg_leverage", "0.95"),
        },
        "batch_sync_count": 0,
    }


def registered_manifests(config, now_ms):
    registry = resolve_manifest_registry(config)
    if registry is not None:
        result = [
            _v4_manifest_entry(item, SHADOW_OBSERVATION_MODE, tiers=registry.shadow_tiers_usdt)
            for item in registry.shadow
        ]
        if config.trade_mode == "SIMULATION" and registry.primary is not None:
            result.append(
                _v4_manifest_entry(registry.primary, "SIMULATION", tiers=registry.shadow_tiers_usdt)
            )
        return result

    # Also detect active V4 rebalancer checkpoint even without state_root/manifests/active_manifests.json.
    try:
        saved = ExecutionReader(config.execution_db).pilot_checkpoint()
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        saved = None
    if isinstance(saved, dict) and saved.get("kind") == REBALANCER_CHECKPOINT_KIND:
        if config.trade_mode == "SIMULATION":
            return [_v4_checkpoint_manifest_entry(saved)]
        return []

    # Legacy R2.2 fallback only when no V4 manifests are configured.
    result = [manifest(k, SHADOW_OBSERVATION_MODE, now_ms) for k in PILOT_STRATEGIES]
    if config.trade_mode == "SIMULATION":
        result.append(manifest(PRIMARY, "SIMULATION", now_ms))
    return result


def observed_paper_snapshot(row, ns):
    """Reconcile the rebuilt ledger against the separately persisted paper account projection."""
    orders = tuple(
        ObservedOrderSnapshot(
            client_order_id=o["client_order_id"],
            symbol=o["symbol"],
            side=1 if o["side"] == "BUY" else -1,
            order_state=OrderState(o["state"]),
            original_qty=o["original_qty"],
            cumulative_filled_qty=o["filled_qty"],
            remaining_qty=o["remaining_qty"],
            order_px=o["order_px"],
            reduce_only=o["reduce_only"],
            intent_kind=IntentKind(o["intent_kind"]),
            exchange_event_ns=ns,
            order_type=OrderType(o["order_type"]),
            stop_px=o["stop_px"],
        )
        for o in row["open_orders"]
    )
    return ObservedAccountSnapshot(
        checkpoint_ns=ns,
        connection_epoch=row["connection_epoch"],
        cash=Decimal(row["cash_usdt"]),
        total_fees_usdt=Decimal(row["total_fees_usdt"]),
        positions={p["symbol"]: Decimal(p["signed_qty"]) for p in row["positions"]},
        open_orders=orders,
    )


def paper_opportunities(config, now_ms, episode_id=None):
    if config.trade_mode != "SIMULATION":
        return []
    saved = ExecutionReader(config.execution_db).pilot_checkpoint()
    if not saved:
        return []

    # Generic ABI-V4 PortfolioRebalancer checkpoint projection.
    if saved.get("kind") == REBALANCER_CHECKPOINT_KIND:
        latest = saved.get("latest_decision")
        if not isinstance(latest, dict):
            return []
        t = latest.get("as_of_ms", latest.get("decision_ms"))
        if type(t) is not int or t > now_ms:
            return []
        base_manifest = _v4_checkpoint_manifest_entry(saved)
        weights = latest.get("target_weights") or {}
        stops = latest.get("catastrophe_stops") or {}
        marks = latest.get("marks") or {}
        active_stops = saved.get("active_stops") or {}
        items = []
        for symbol, raw_w in sorted(weights.items()):
            if symbol not in config.symbols:
                continue
            w = Decimal(str(raw_w))
            paper_id = f"SIMULATION:{saved['strategy_id']}:{symbol}:{t}"
            if episode_id and episode_id != paper_id:
                continue
            direction = "LONG" if w > 0 else ("SHORT" if w < 0 else None)
            hard_stop = (active_stops.get(symbol) or {}).get("stop_px") or stops.get(symbol)
            items.append(
                {
                    **base_manifest,
                    "symbol": symbol,
                    "as_of_ms": t,
                    "decision_kind": "PORTFOLIO_TARGET_WEIGHT",
                    "direction": direction,
                    "target_weight": str(raw_w),
                    "decision_sha256": latest.get("decision_sha256"),
                    "market_status": "WATCH" if direction is not None else "NO_SETUP",
                    "episode_state": "TRIGGERED" if direction is not None else "CANDIDATE",
                    "episode_id": paper_id,
                    "revision": int(saved.get("cycle_count", 1)),
                    "family": "PORTFOLIO_TARGET_WEIGHT",
                    "card_id": saved.get("state_sha256") or latest.get("decision_sha256"),
                    "geometry": {
                        "entry_price": marks.get(symbol),
                        "hard_stop": hard_stop,
                        "targets": [],
                    },
                    "freshness_status": (
                        "STALE" if now_ms - t > config.market_ttl_ms else "AVAILABLE"
                    ),
                }
            )
        return items

    # Legacy R2.2 fallback projection.
    if saved.get("spec_sha256") != PILOT_STRATEGIES[PRIMARY].digest:
        return []
    items = []
    for symbol, d in sorted(saved["latest"].items()):
        t = d["as_of_ms"]
        paper_id = "SIMULATION:" + d["episode_id"]
        if t > now_ms or symbol not in config.symbols or (episode_id and episode_id != paper_id):
            continue
        items.append(
            {
                **manifest(PRIMARY, "SIMULATION", t),
                **d,
                "market_status": "WATCH",
                "episode_state": "TRIGGERED",
                "episode_id": paper_id,
                "family": d["decision_kind"],
                "card_id": d["next_state_sha256"],
                "geometry": {
                    "entry_price": d["entry_price"],
                    "hard_stop": d["stop_price"],
                    "targets": [],
                },
                "freshness_status": "STALE" if now_ms - t > config.market_ttl_ms else "AVAILABLE",
            }
        )
    return items
