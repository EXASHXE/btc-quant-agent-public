"""quant-execution-worker: Execution worker owning execution/trade_execution.sqlite.

Thin backward-compatible façade delegating to ``quant_api.worker.*``.
Release default stays TRADE_MODE=DISABLED; the Stage B harness is isolated from API and CLI modes.
"""

from __future__ import annotations

from .worker import (
    _DEFAULT_FILL_MARKS,
    ALLOWED_LAYER3_GOVERNANCE_CEILINGS,
    DEFAULT_INITIAL_CASH,
    DEFAULT_SHADOW_SLIPPAGE_BPS,
    ExecutionWorker,
    Exposure,
    LiveExecutionSupervisor,
    PersistenceQuarantineError,
    StageBWorkerConfig,
    _is_hold_strategy,
    _registry_identity_key,
    build_worker_cli_parser,
    main,
    validate_loaded_portfolio_plugin,
    validate_manifest_registry,
)

__all__ = [
    "ALLOWED_LAYER3_GOVERNANCE_CEILINGS",
    "DEFAULT_INITIAL_CASH",
    "DEFAULT_SHADOW_SLIPPAGE_BPS",
    "_DEFAULT_FILL_MARKS",
    "ExecutionWorker",
    "Exposure",
    "LiveExecutionSupervisor",
    "PersistenceQuarantineError",
    "StageBWorkerConfig",
    "_is_hold_strategy",
    "_registry_identity_key",
    "build_worker_cli_parser",
    "main",
    "validate_loaded_portfolio_plugin",
    "validate_manifest_registry",
]
