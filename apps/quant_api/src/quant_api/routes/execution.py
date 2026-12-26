"""Execution snapshot, SIMULATION command boundary, and pure trade preview routes."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from quant_core.strategy_contracts import canonical_sha256

from ..auth import authenticate, authenticate_principal
from ..execution_worker import ExecutionWorker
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


@router.post("/v1/commands")
def post_command(request: Request, payload: CommandRequest):
    _scopes, principal = authenticate_principal(request)
    state = request.app.state
    config = state.config
    now_ms = state.now()
    # Hard safety boundary: TRADE_MODE=DISABLED fails closed; LIVE remains blocked.
    if config.trade_mode != "SIMULATION":
        return JSONResponse(
            envelope(
                ["terminal_app", "trade_execution"],
                now_ms,
                status="UNAVAILABLE",
                accepted=False,
                reason="TRADE_MODE_DISABLED",
                trade_mode=config.trade_mode,
            ),
            status_code=403,
        )
    if payload.command_type in HIGH_IMPACT_COMMANDS and not payload.confirm:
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

    worker: ExecutionWorker | None = state.execution_worker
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
