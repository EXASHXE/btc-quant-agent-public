"""Health, incidents, ops telemetry, and notification receipt routes."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from ..auth import authenticate, authenticate_principal
from ..readers import ops
from ..schemas import NotificationReceiptRequest, envelope
from ..stores._sqlite import read_batch

router = APIRouter(tags=["ops"])


@router.get("/v1/health")
def health(request: Request):
    state = request.app.state
    config = state.config
    return envelope(
        ["quant_api"],
        state.now(),
        trade_mode=config.trade_mode,
        auth_mode=config.auth_mode,
        build_pin=config.build_pin,
        liveness="OK",
        databases={
            name: {k: v for k, v in probe.items() if k != "size_bytes"}
            for name, probe in ops.probes(config).items()
        },
    )


@router.get("/v1/incidents")
def get_incidents(request: Request):
    authenticate(request)
    state = request.app.state
    return ops.incidents(state.config, state.now())


@router.get("/v1/ops")
@read_batch()
def get_ops(request: Request):
    authenticate(request)
    state = request.app.state
    return ops.ops(state.config, state.now(), store=state.store)


@router.get("/v1/notifications")
@read_batch()
def get_notifications(
    request: Request,
    unacknowledged_critical: bool = Query(False),
    limit: int = Query(100, ge=1, le=500),
):
    authenticate(request)
    state = request.app.state
    items = state.store.list_notifications(
        unacknowledged_critical_only=unacknowledged_critical, limit=limit
    )
    return envelope(
        ["terminal_app"],
        state.now(),
        notifications=items,
        unacknowledged_critical_count=sum(1 for i in items if i["unacknowledged_critical"]),
    )


@router.post("/v1/notifications/receipt")
def post_notification_receipt(request: Request, payload: NotificationReceiptRequest):
    _scopes, device_id = authenticate_principal(request)
    state = request.app.state
    try:
        state.notifier.receipt(
            payload.dedupe_key,
            payload.revision,
            payload.state,
            payload.evidence_id,
        )
    except ValueError as exc:
        code = str(exc) or "INVALID_RECEIPT"
        status_code = 409 if code in ("RECEIPT_ORDER", "RECEIPT_CONFLICT") else 422
        return JSONResponse(
            envelope(["terminal_app"], state.now(), status="UNAVAILABLE", reason=code),
            status_code=status_code,
        )
    return envelope(
        ["terminal_app"],
        state.now(),
        dedupe_key=payload.dedupe_key,
        revision=payload.revision,
        state=payload.state,
        device_id=device_id,
        receipts=list(state.store.receipts(payload.dedupe_key, payload.revision)),
    )
