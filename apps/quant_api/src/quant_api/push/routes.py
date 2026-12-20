"""Authenticated FastAPI APIRouter for UnifiedPush installation lifecycle and relaunch reconciliation."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import Field, StrictStr

from ..auth import authenticate, authenticate_principal
from ..config import Config
from ..schemas import StrictModel, envelope
from ..terminal_store import TerminalStore
from .escalation import escalation_summary, reconcile_on_relaunch
from .notifier import PushNotifier
from .registry import PushInstallationRegistry


class PushInstallationRegisterRequest(StrictModel):
    installation_id: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    distributor: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    endpoint_url: StrictStr = Field(min_length=1, max_length=1024)


class PushReconcileRequest(StrictModel):
    installation_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    include_expired: bool = False
    limit: int = Field(default=100, ge=1, le=500)


def build_push_router(
    config: Config,
    store: TerminalStore,
    notifier: PushNotifier,
    now: Callable[[], int],
    *,
    critical_receipt_sla_sec: int = 60,
    registry: PushInstallationRegistry | None = None,
) -> APIRouter:
    """Build mountable APIRouter for UnifiedPush installation management & relaunch reconciliation.

    Controller integration snippet (2 lines in ``app.py``)::

        from .push.routes import build_push_router
        app.include_router(build_push_router(config, app.state.store, app.state.notifier, app.state.now))
    """
    del config
    reg = registry or PushInstallationRegistry(store)
    # If the active push adapter supports installation registry routing, attach it automatically.
    attach = getattr(getattr(notifier, "adapter", None), "attach_registry", None)
    if callable(attach):
        attach(reg)

    router = APIRouter(tags=["push"])

    @router.post("/v1/push/installations/register")
    def register_installation(
        request: Request, payload: PushInstallationRegisterRequest
    ) -> Any:
        _scopes, principal = authenticate_principal(request)
        now_ms = now()
        try:
            record = reg.register(
                installation_id=payload.installation_id,
                distributor=payload.distributor,
                endpoint_url=payload.endpoint_url,
                now_ms=now_ms,
            )
        except ValueError as exc:
            return JSONResponse(
                envelope(["terminal_app"], now_ms, status="UNAVAILABLE", reason=str(exc)),
                status_code=422,
            )
        return envelope(
            ["terminal_app"],
            now_ms,
            device_id=principal,
            installation=record,
        )

    @router.delete("/v1/push/installations/{installation_id}")
    def unregister_installation(request: Request, installation_id: str) -> Any:
        _scopes, principal = authenticate_principal(request)
        now_ms = now()
        try:
            record = reg.unregister(installation_id, now_ms)
        except ValueError as exc:
            return JSONResponse(
                envelope(["terminal_app"], now_ms, status="UNAVAILABLE", reason=str(exc)),
                status_code=422,
            )
        return envelope(
            ["terminal_app"],
            now_ms,
            device_id=principal,
            installation_id=installation_id,
            unregistered=record is not None,
            installation=record,
        )

    @router.get("/v1/push/installations")
    def list_installations(request: Request) -> Any:
        authenticate(request)
        now_ms = now()
        items = reg.list_installations()
        summary = escalation_summary(
            store,
            now_ms,
            critical_receipt_sla_sec=critical_receipt_sla_sec,
        )
        return envelope(
            ["terminal_app"],
            now_ms,
            installations=items,
            active_count=sum(1 for i in items if i["active"]),
            escalation_summary=summary,
        )

    @router.post("/v1/push/reconcile")
    def reconcile_push(request: Request, payload: PushReconcileRequest) -> Any:
        _scopes, principal = authenticate_principal(request)
        now_ms = now()
        try:
            result = reconcile_on_relaunch(
                store,
                payload.installation_id,
                now_ms,
                include_expired=payload.include_expired,
                limit=payload.limit,
            )
        except ValueError as exc:
            return JSONResponse(
                envelope(["terminal_app"], now_ms, status="UNAVAILABLE", reason=str(exc)),
                status_code=422,
            )
        return envelope(
            ["terminal_app"],
            now_ms,
            device_id=principal,
            **result,
        )

    return router
