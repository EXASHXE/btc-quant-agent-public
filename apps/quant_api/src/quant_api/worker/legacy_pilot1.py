"""Legacy Pilot-1 (single-symbol P taker book) lifecycle helpers for ExecutionWorker."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from quant_core.execution_kernel import (
    AccountState,
    ExecutionDisabledError,
    ExecutionSafetyEngine,
)
from quant_core.pilot1 import PRIMARY
from quant_core.pilot1_simulation import PilotSimulation
from quant_transport.trade_routes import TradeMode

from ..execution_store import ExecutionReader

if TYPE_CHECKING:
    from .runtime import ExecutionWorker


def build_legacy_pilot(
    worker: ExecutionWorker,
    engine: ExecutionSafetyEngine,
    ledger: Any,
) -> PilotSimulation:
    """Instantiate and restore legacy PilotSimulation from persisted checkpoint."""
    pilot = PilotSimulation(
        PRIMARY,
        worker.now(),
        engine=engine,
        filter_resolver=worker.filter_resolver,
    )
    checkpoint = ExecutionReader(worker.config.execution_db).pilot_checkpoint()
    if checkpoint:
        pilot.restore(checkpoint)
    elif ledger.intent_events:
        raise ExecutionDisabledError("PILOT_REQUIRES_ISOLATED_LEDGER")
    return pilot


def initialize_pilot_cursor(worker: ExecutionWorker, previous_slot_ms: int) -> None:
    """Persist the first slot to attempt before either shadow lane can write."""
    with worker._lock:
        worker._assert_not_quarantined()
        if worker.pilot is None:
            raise ExecutionDisabledError("PILOT_REQUIRES_SIMULATION")
        if worker.pilot.last_ms is None:
            worker.pilot.last_ms = previous_slot_ms
            worker._persist_snapshot()


def run_pilot_cycle(worker: ExecutionWorker, frame: Any, marks: Any, funding: Any = ()) -> Any:
    """Drive the isolated P taker book from completed slots only."""
    with worker._lock:
        worker._assert_not_quarantined()
        if worker.pilot is None or worker.config.trade_mode != TradeMode.SIMULATION.value:
            raise ExecutionDisabledError("PILOT_REQUIRES_SIMULATION")
        if worker._kill_switch_armed or worker._engine.account_state not in (
            AccountState.ACTIVE,
            AccountState.READY,
        ):
            raise ExecutionDisabledError("PILOT_ACCOUNT_BLOCKED")
        if worker.pilot.last_ms is not None and frame.bar_cutoff_ms <= worker.pilot.last_ms:
            raise ValueError("STALE_PILOT_CYCLE")
        try:
            decisions = worker.pilot.cycle(frame, marks, funding)
            worker._persist_snapshot()
        except Exception:
            worker._persistence_uncertain = True
            worker._quarantined_engine = worker._engine
            raise
        worker.pilot.postings.clear()
        worker.pilot.decisions = worker.pilot.checkpoint()["decisions"]
        return decisions
