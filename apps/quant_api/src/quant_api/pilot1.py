"""Opt-in Stage A entry points. Shadow state is separate for each registered identity."""

from decimal import Decimal

from quant_core.execution_kernel import (
    IntentKind,
    ObservedAccountSnapshot,
    ObservedOrderSnapshot,
    OrderState,
    OrderType,
)
from quant_core.pilot1 import PILOT_STRATEGIES, PRIMARY, THRESHOLDS, PilotStrategy, thresholds_at
from quant_core.shadow_v2 import SHADOW_OBSERVATION_MODE, ShadowLaneV2

from .execution_store import ExecutionReader


class PilotRuntime:
    """Each shadow receives only its own read-only lifecycle views."""

    def __init__(self, config, worker=None, *, filter_resolver=None):
        self.config = config
        self.worker = worker
        self.lanes = None
        self.filter_resolver = filter_resolver

    def run_cycle(self, frame, *, shadow_positions=None, marks=None, funding=()):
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
    lanes = {}
    for name, plugin in PILOT_STRATEGIES.items():
        lane = ShadowLaneV2(config.domain("prospective_scorecard"))
        lane.register(plugin if filter_resolver is None else PilotStrategy(name, filter_resolver))
        lanes[name] = lane
    return lanes


def manifest(name, mode, now_ms):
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


def registered_manifests(config, now_ms):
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
    if not saved or saved["spec_sha256"] != PILOT_STRATEGIES[PRIMARY].digest:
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
