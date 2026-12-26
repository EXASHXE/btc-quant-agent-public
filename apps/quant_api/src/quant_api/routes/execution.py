"""Execution snapshot, SIMULATION command boundary, and pure trade preview routes."""

from __future__ import annotations

import sqlite3
from decimal import Decimal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from quant_core.manifest import (
    ACTIVE_EXPOSURE_MODES,
    ManifestLoadError,
    ManifestStore,
    ManifestStoreConflictError,
)
from quant_core.portfolio_v2 import HOLD_STRATEGY_IDS
from quant_core.strategy_contracts import canonical_sha256
from quant_core.strategy_v2 import ZERO, format_canonical_decimal, parse_strict_decimal

from ..auth import authenticate, authenticate_principal
from ..execution_store import ExecutionReader
from ..preview import trade_preview
from ..readers import ops
from ..schemas import HIGH_IMPACT_COMMANDS, CommandRequest, Preview, envelope
from ..stores._sqlite import read_batch

router = APIRouter(tags=["execution"])


@router.get("/v1/execution")
@read_batch()
def get_execution(request: Request, limit: int = Query(50, ge=1, le=200)):
    authenticate(request)
    state = request.app.state
    config = state.config
    now_ms = state.now()
    portfolio_manifest = ops.active_portfolio_manifest(config, now_ms)
    snap = state.execution_reader.read_snapshot(limit=limit)
    if snap is None:
        return envelope(
            ["trade_execution"],
            status="UNAVAILABLE",
            trade_mode=config.trade_mode,
            worker_state=None,
            fills=[],
            order_events=[],
            reconciliations=[],
            risk_state_events=[],
            commands=state.store.list_commands(limit=limit),
            pending_user_actions=[],
            execution_lift=state.execution_reader.read_execution_lift(),
            portfolio_manifest=portfolio_manifest,
        )
    ws = snap["worker_state"]
    return envelope(
        ["trade_execution", "terminal_app"],
        ws["updated_ms"],
        status="AVAILABLE",
        trade_mode=ws["trade_mode"],
        worker_state=ws,
        fills=snap["fills"],
        order_events=snap["order_events"],
        reconciliations=snap["reconciliations"],
        risk_state_events=snap["risk_state_events"],
        commands=snap["commands"],
        pending_user_actions=snap["pending_user_actions"],
        execution_lift=state.execution_reader.read_execution_lift(),
        portfolio_manifest=portfolio_manifest,
    )


def _reject_cmd(now_ms: int, reason: str, status_code: int, *, trade_mode: str) -> JSONResponse:
    return JSONResponse(
        envelope(
            ["terminal_app", "trade_execution"],
            now_ms,
            status="UNAVAILABLE",
            accepted=False,
            reason=reason,
            trade_mode=trade_mode,
        ),
        status_code=status_code,
    )


def _is_hold_id(strategy_id: str | None) -> bool:
    return isinstance(strategy_id, str) and (
        strategy_id in HOLD_STRATEGY_IDS or strategy_id.upper() in HOLD_STRATEGY_IDS
    )


def _prevalidate_strategy_command(config, payload: CommandRequest) -> tuple[int, str] | None:
    store = ManifestStore(config.state_root)
    if payload.command_type == "STRATEGY_SET_MODE":
        sid = payload.strategy_id
        mode = payload.target_mode
        if not sid or not mode:
            return 422, "MISSING_STRATEGY_MODE_FIELDS"
        if _is_hold_id(sid):
            return 409, "STRATEGY_ON_HOLD"
        if not store.exists():
            return 409, "STRATEGY_STORE_NOT_INITIALIZED"
        doc = store.load()
        entry = doc.entry_by_id(sid)
        if entry is None:
            return 404, "STRATEGY_NOT_FOUND"
        if entry.qualification != "QUALIFIED":
            return 409, "STRATEGY_NOT_QUALIFIED"
        running = False
        if (
            config.trade_mode == "SIMULATION"
            and doc.reload_required
            and entry.mode not in ACTIVE_EXPOSURE_MODES
        ):
            checkpoint = ExecutionReader(config.execution_db).pilot_checkpoint()
            running = sid in ops.loaded_strategy_modes(checkpoint)
        if mode in ("SHADOW", "INACTIVE") and (running or entry.mode in ACTIVE_EXPOSURE_MODES):
            return 409, "ACTIVE_STRATEGY_REQUIRES_ALLOCATIONS_OR_FLATTEN"
        if mode in ("PAUSE_NEW_ENTRIES", "FLATTEN_AND_PAUSE") and not (
            running or entry.mode in ACTIVE_EXPOSURE_MODES
        ):
            return 409, "STRATEGY_NOT_ACTIVE"
        if mode == "ACTIVE" and entry.mode not in ("PAUSE_NEW_ENTRIES", "ACTIVE"):
            return 409, "STRATEGY_REQUIRES_ALLOCATION"
        return None

    if payload.command_type == "STRATEGY_SET_ALLOCATIONS":
        allocs = payload.allocations
        if allocs is None or not isinstance(allocs, dict):
            return 422, "INVALID_ALLOCATIONS"
        if not store.exists():
            return 409, "STRATEGY_STORE_NOT_INITIALIZED"
        doc = store.load()
        total = ZERO
        for sid, raw_w in allocs.items():
            if _is_hold_id(sid):
                return 409, "STRATEGY_ON_HOLD"
            entry = doc.entry_by_id(sid)
            if entry is None:
                return 404, "STRATEGY_NOT_FOUND"
            if entry.qualification != "QUALIFIED":
                return 409, "STRATEGY_NOT_QUALIFIED"
            try:
                w = parse_strict_decimal(raw_w, "allocation", nonnegative=True)
            except Exception:  # noqa: BLE001
                return 422, "INVALID_ALLOCATIONS"
            assert w is not None
            if w > Decimal("1"):
                return 422, "INVALID_ALLOCATIONS"
            if w > ZERO and entry.governance_ceiling != "ELIGIBLE_ALLOWED":
                return 409, "SHADOW_ONLY_BLOCKED_FROM_LAYER3"
            total += w
        if total > Decimal("1"):
            return 422, "ALLOCATION_BUDGET_EXCEEDED"
        return None
    return None


@router.post("/v1/commands")
def post_command(request: Request, payload: CommandRequest):
    _scopes, principal = authenticate_principal(request)
    state = request.app.state
    config = state.config
    now_ms = state.now()
    is_shadow_toggle = (
        payload.command_type == "STRATEGY_SET_MODE"
        and payload.target_mode in ("SHADOW", "INACTIVE")
    )
    is_flatten_and_pause = (
        payload.command_type == "STRATEGY_SET_MODE"
        and payload.target_mode == "FLATTEN_AND_PAUSE"
    )
    # Shadow horse-race toggle (SHADOW <-> INACTIVE) is virtual-only and allowed in DISABLED,
    # SIMULATION, and LIVE_PILOT. All active/allocation/order commands remain SIMULATION-only.
    if is_shadow_toggle:
        if config.trade_mode not in ("DISABLED", "SIMULATION", "LIVE_PILOT"):
            return _reject_cmd(now_ms, "TRADE_MODE_DISABLED", 403, trade_mode=config.trade_mode)
    elif config.trade_mode != "SIMULATION":
        return _reject_cmd(now_ms, "TRADE_MODE_DISABLED", 403, trade_mode=config.trade_mode)

    if (payload.command_type in HIGH_IMPACT_COMMANDS or is_flatten_and_pause) and not payload.confirm:
        return JSONResponse(
            envelope(
                ["terminal_app", "trade_execution"],
                now_ms,
                status="UNAVAILABLE",
                accepted=False,
                reason="EXPLICIT_CONFIRMATION_REQUIRED",
                command_type=payload.command_type,
                trade_mode=config.trade_mode,
            ),
            status_code=422,
        )

    if payload.command_type in ("STRATEGY_SET_MODE", "STRATEGY_SET_ALLOCATIONS"):
        pre_err = _prevalidate_strategy_command(config, payload)
        if pre_err is not None:
            return _reject_cmd(now_ms, pre_err[1], pre_err[0], trade_mode=config.trade_mode)

    body_dict = payload.model_dump()
    digest = canonical_sha256(body_dict)
    try:
        created, cmd_record = state.store.enqueue_command(
            idempotency_key=payload.idempotency_key,
            command_type=payload.command_type,
            schema_version=payload.command_version,
            payload_sha256=digest,
            payload=body_dict,
            submitted_by=principal,
            submitted_ms=now_ms,
        )
    except ValueError as exc:
        return JSONResponse(
            envelope(
                ["terminal_app"],
                now_ms,
                status="UNAVAILABLE",
                accepted=False,
                reason=str(exc),
            ),
            status_code=409,
        )

    if not created:
        replay_status = cmd_record["status"]
        replay_result = cmd_record["result"]
        if replay_status == "PENDING":
            worker_rec = state.execution_reader.get_command_execution(
                cmd_record["idempotency_key"]
            )
            if worker_rec is not None:
                replay_status = worker_rec["status"]
                replay_result = worker_rec["result"]
                state.store.update_command_status(
                    cmd_record["idempotency_key"],
                    status=replay_status,
                    result=replay_result,
                )
        return envelope(
            ["terminal_app", "trade_execution"],
            now_ms,
            idempotent_replay=True,
            command_id=cmd_record["command_id"],
            idempotency_key=cmd_record["idempotency_key"],
            command_type=cmd_record["command_type"],
            command_status=replay_status,
            result=replay_result,
            trade_mode=config.trade_mode,
        )

    if is_shadow_toggle:
        assert payload.strategy_id is not None and payload.target_mode is not None
        try:
            doc = ManifestStore(config.state_root).set_mode(
                payload.strategy_id,
                payload.target_mode,
                expected_version=payload.expected_version,
                mark_reload_required=False,
            )
        except ManifestStoreConflictError as exc:
            state.store.update_command_status(
                cmd_record["idempotency_key"],
                status="REJECTED",
                result={"accepted": False, "reason": exc.code},
            )
            return _reject_cmd(now_ms, exc.code, 409, trade_mode=config.trade_mode)
        except ManifestLoadError as exc:
            state.store.update_command_status(
                cmd_record["idempotency_key"],
                status="REJECTED",
                result={"accepted": False, "reason": exc.code},
            )
            return _reject_cmd(now_ms, exc.code, 409, trade_mode=config.trade_mode)
        res = {
            "accepted": True,
            "status": payload.target_mode,
            "strategy_id": payload.strategy_id,
            "mode": payload.target_mode,
            "config_version": doc.config_version,
            "active_config_version": doc.active_config_version,
            "reload_required": doc.reload_required,
        }
        state.store.update_command_status(
            cmd_record["idempotency_key"], status="PROCESSED", result=res
        )
        return envelope(
            ["terminal_app"],
            now_ms,
            idempotent_replay=False,
            command_id=cmd_record["command_id"],
            idempotency_key=cmd_record["idempotency_key"],
            command_type=cmd_record["command_type"],
            command_status="PROCESSED",
            result=res,
            trade_mode=config.trade_mode,
        )

    if payload.command_type == "STRATEGY_SET_ALLOCATIONS":
        assert payload.allocations is not None
        try:
            doc = ManifestStore(config.state_root).set_allocations(
                payload.allocations,
                expected_version=payload.expected_version,
                mark_reload_required=True,
            )
        except ManifestStoreConflictError as exc:
            state.store.update_command_status(
                cmd_record["idempotency_key"],
                status="REJECTED",
                result={"accepted": False, "reason": exc.code},
            )
            return _reject_cmd(now_ms, exc.code, 409, trade_mode=config.trade_mode)
        except ManifestLoadError as exc:
            state.store.update_command_status(
                cmd_record["idempotency_key"],
                status="REJECTED",
                result={"accepted": False, "reason": exc.code},
            )
            return _reject_cmd(now_ms, exc.code, 409, trade_mode=config.trade_mode)
        res = {
            "accepted": True,
            "status": "ALLOCATIONS_SAVED_RELOAD_REQUIRED",
            "allocations": {
                e.strategy_id: format_canonical_decimal(e.allocation) or "0"
                for e in doc.catalog
                if e.allocation > ZERO
            },
            "config_version": doc.config_version,
            "active_config_version": doc.active_config_version,
            "reload_required": doc.reload_required,
        }
        state.store.update_command_status(
            cmd_record["idempotency_key"], status="PROCESSED", result=res
        )
        return envelope(
            ["terminal_app"],
            now_ms,
            idempotent_replay=False,
            command_id=cmd_record["command_id"],
            idempotency_key=cmd_record["idempotency_key"],
            command_type=cmd_record["command_type"],
            command_status="PROCESSED",
            result=res,
            trade_mode=config.trade_mode,
        )

    worker = state.execution_worker
    if worker is not None:
        try:
            exec_res = worker.execute_command(
                command_id=cmd_record["command_id"],
                idempotency_key=cmd_record["idempotency_key"],
                command_type=cmd_record["command_type"],
                payload=body_dict,
            )
        except (OSError, sqlite3.Error):
            return JSONResponse(
                envelope(
                    ["terminal_app", "trade_execution"],
                    now_ms,
                    status="UNAVAILABLE",
                    accepted=False,
                    reason="PERSISTENCE_COMMIT_FAILED",
                    command_id=cmd_record["command_id"],
                    idempotency_key=cmd_record["idempotency_key"],
                    command_type=cmd_record["command_type"],
                    command_status="PENDING",
                    trade_mode=config.trade_mode,
                ),
                status_code=503,
            )
        if exec_res.get("reason") == "PERSISTENCE_RECOVERY_REQUIRED":
            return JSONResponse(
                envelope(
                    ["terminal_app", "trade_execution"],
                    now_ms,
                    status="UNAVAILABLE",
                    accepted=False,
                    reason="PERSISTENCE_RECOVERY_REQUIRED",
                    command_id=cmd_record["command_id"],
                    idempotency_key=cmd_record["idempotency_key"],
                    command_type=cmd_record["command_type"],
                    command_status="PENDING",
                    result=exec_res,
                    trade_mode=config.trade_mode,
                ),
                status_code=503,
            )
        final_status = "PROCESSED" if exec_res.get("accepted") else "REJECTED"
        state.store.update_command_status(
            cmd_record["idempotency_key"], status=final_status, result=exec_res
        )
        http_status = 200 if exec_res.get("accepted") else 422
        return JSONResponse(
            envelope(
                ["terminal_app", "trade_execution"],
                now_ms,
                idempotent_replay=False,
                command_id=cmd_record["command_id"],
                idempotency_key=cmd_record["idempotency_key"],
                command_type=cmd_record["command_type"],
                command_status=final_status,
                result=exec_res,
                trade_mode=config.trade_mode,
            ),
            status_code=http_status,
        )

    # Out-of-process worker mode: command persisted durably in terminal_app.sqlite for worker pickup.
    return JSONResponse(
        envelope(
            ["terminal_app"],
            now_ms,
            idempotent_replay=False,
            command_id=cmd_record["command_id"],
            idempotency_key=cmd_record["idempotency_key"],
            command_type=cmd_record["command_type"],
            command_status="PENDING",
            result={"accepted": True, "status": "QUEUED_FOR_WORKER"},
            trade_mode=config.trade_mode,
        ),
        status_code=202,
    )


@router.post("/v1/trade/preview")
def preview(request: Request, payload: Preview):
    scopes = authenticate(request)
    state = request.app.state
    config = state.config
    try:
        return trade_preview(config, state.now(), payload, scopes)
    except (ValueError, AssertionError, ArithmeticError, TypeError):
        return JSONResponse(
            envelope(
                ["client_preview"],
                state.now(),
                valid=False,
                rejection_reasons=["INVALID_PREVIEW_INPUT"],
                legs=[],
                plan_sha256=None,
                estimated_fee=None,
                estimated_net_rr=None,
                trade_mode=config.trade_mode,
            ),
            status_code=422,
        )
