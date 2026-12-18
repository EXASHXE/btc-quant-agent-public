"""Loopback-only application factory, pure trade preview, push receipts, AI runs, and attribution."""

import argparse
import time
from pathlib import Path

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.datastructures import MutableHeaders
from starlette.middleware.cors import CORSMiddleware

from .agent.memory import StructuredMemory
from .agent.runtime import AgentRuntime, AIProvider
from .agent.tools import ToolBox
from .auth import AuthError, authenticate, authenticate_principal
from .config import FRAMES, ORIGINS, Config
from .preview import trade_preview
from .push.notifier import OfflineNoopPushAdapter, PushAdapter, PushNotifier, Severity
from .push.ntfy import NtfyPushAdapter
from .readers import attribution, market, opportunities, ops, risk
from .schemas import (
    AIRunRequest,
    NotificationReceiptRequest,
    PersonalMemoryRequest,
    Preview,
    envelope,
)
from .streams.sse import EventBuffer, events
from .terminal_store import TerminalStore

__all__ = ["OriginBoundary", "build_push_adapter", "create_app", "main", "trade_preview"]


def build_push_adapter(
    config: Config,
    *,
    ntfy_token: str | None = None,
    transport=None,
) -> PushAdapter:
    """Build explicit offline-safe push adapter from Config; default remains OfflineNoop."""
    if not config.ntfy_base_url:
        return OfflineNoopPushAdapter()
    if not ntfy_token or transport is None:
        raise ValueError("NTFY_EXPLICIT_TOKEN_AND_TRANSPORT_REQUIRED")
    topics = {Severity(k): v for k, v in config.ntfy_topics}
    return NtfyPushAdapter(config.ntfy_base_url, topics, ntfy_token, transport=transport)


class OriginBoundary:
    def __init__(self, app, origins):
        self.app, self.origins = app, frozenset(origins)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def vary(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if "origin" not in {x.strip().lower() for x in headers.get("vary", "").split(",")}:
                    headers.add_vary_header("Origin")
                headers["Cache-Control"] = (
                    "no-cache"
                    if headers.get("content-type", "").startswith("text/event-stream")
                    else "no-store"
                )
            await send(message)

        origins = [v.decode("latin1") for k, v in scope["headers"] if k.lower() == b"origin"]
        if origins and (len(origins) != 1 or origins[0] not in self.origins):
            response = JSONResponse(envelope([], reason="ORIGIN_FORBIDDEN"), status_code=403)
            return await response(scope, receive, vary)
        await self.app(scope, receive, vary)


def create_app(
    config: Config,
    *,
    now=None,
    push_adapter: PushAdapter | None = None,
    max_critical_attempts: int = 3,
    ai_provider: AIProvider | None = None,
):
    app = FastAPI(title="QUANT API", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.config = config
    app.state.now = now or (lambda: time.time_ns() // 1_000_000)
    app.state.store = TerminalStore(config.terminal_db)
    app.state.notifier = PushNotifier(
        app.state.store,
        push_adapter or build_push_adapter(config),
        app.state.now,
        max_critical_attempts=max_critical_attempts,
    )
    app.state.toolbox = ToolBox(config, app.state.store, app.state.now)
    app.state.ai_runtime = AgentRuntime(app.state.toolbox, provider=ai_provider)
    app.state.events = EventBuffer()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(config.origins),
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Last-Event-ID", "X-Idempotency-Key"],
        allow_credentials=False,
    )
    app.add_middleware(OriginBoundary, origins=config.origins)

    @app.exception_handler(AuthError)
    async def auth_error(request, exc):
        return exc.response()

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return JSONResponse(envelope([], reason="INVALID_REQUEST"), status_code=422)

    @app.get("/v1/health")
    def health():
        return envelope(
            ["quant_api"],
            app.state.now(),
            trade_mode="DISABLED",
            build_pin=config.build_pin,
            liveness="OK",
            databases={
                name: {k: v for k, v in probe.items() if k != "size_bytes"}
                for name, probe in ops.probes(config).items()
            },
        )

    @app.get("/v1/market")
    def get_market(request: Request):
        authenticate(request, "public_read")
        return market.panorama(config, app.state.now())

    @app.get("/v1/bars")
    def get_bars(request: Request, symbol: str, frame: str, limit: int = Query(100, ge=1, le=500)):
        authenticate(request, "public_read")
        if frame not in FRAMES or symbol not in config.symbols:
            return JSONResponse(envelope([], reason="INVALID_SYMBOL_OR_FRAME"), status_code=422)
        return market.bars(config, app.state.now(), symbol, frame, limit)

    @app.get("/v1/opportunities")
    def get_opportunities(request: Request):
        authenticate(request, "public_read")
        return opportunities.opportunities(config, app.state.now())

    @app.get("/v1/opportunities/{episode_id}")
    def get_opportunity(request: Request, episode_id: str):
        scopes = authenticate(request, "public_read")
        if len(episode_id) > 128:
            return JSONResponse(envelope([], reason="INVALID_EPISODE"), status_code=422)
        return opportunities.opportunities(
            config, app.state.now(), episode_id, private="private_read" in scopes
        )

    @app.get("/v1/risk")
    def get_risk(request: Request):
        authenticate(request, "private_read")
        return risk.risk(config, app.state.now())

    @app.get("/v1/incidents")
    def get_incidents(request: Request):
        authenticate(request, "public_read")
        return ops.incidents(config, app.state.now())

    @app.get("/v1/ops")
    def get_ops(request: Request):
        authenticate(request, "public_read")
        return ops.ops(config, app.state.now(), store=app.state.store)

    @app.get("/v1/notifications")
    def get_notifications(
        request: Request,
        unacknowledged_critical: bool = Query(False),
        limit: int = Query(100, ge=1, le=500),
    ):
        authenticate(request, "public_read")
        items = app.state.store.list_notifications(
            unacknowledged_critical_only=unacknowledged_critical, limit=limit
        )
        return envelope(
            ["terminal_app"],
            app.state.now(),
            notifications=items,
            unacknowledged_critical_count=sum(1 for i in items if i["unacknowledged_critical"]),
        )

    @app.post("/v1/notifications/receipt")
    def post_notification_receipt(request: Request, payload: NotificationReceiptRequest):
        _scopes, device_id = authenticate_principal(request, "private_read")
        if payload.state == "DEVICE_RECEIPT" and payload.evidence_id.lower().startswith("ui-"):
            return JSONResponse(
                envelope(
                    ["terminal_app"],
                    app.state.now(),
                    status="UNAVAILABLE",
                    reason="DEVICE_RECEIPT_ORIGIN_FORBIDDEN",
                ),
                status_code=422,
            )
        try:
            app.state.notifier.receipt(
                payload.dedupe_key,
                payload.revision,
                payload.state,
                payload.evidence_id,
            )
        except ValueError as exc:
            code = str(exc) or "INVALID_RECEIPT"
            status_code = 409 if code in ("RECEIPT_ORDER", "RECEIPT_CONFLICT") else 422
            return JSONResponse(
                envelope(["terminal_app"], app.state.now(), status="UNAVAILABLE", reason=code),
                status_code=status_code,
            )
        return envelope(
            ["terminal_app"],
            app.state.now(),
            dedupe_key=payload.dedupe_key,
            revision=payload.revision,
            state=payload.state,
            device_id=device_id,
            receipts=list(app.state.store.receipts(payload.dedupe_key, payload.revision)),
        )

    @app.post("/v1/trade/preview")
    def preview(request: Request, payload: Preview):
        scopes = authenticate(request, "public_read")
        try:
            return trade_preview(config, app.state.now(), payload, scopes)
        except (ValueError, AssertionError, ArithmeticError, TypeError):
            return JSONResponse(
                envelope(
                    ["client_preview"],
                    app.state.now(),
                    valid=False,
                    rejection_reasons=["INVALID_PREVIEW_INPUT"],
                    legs=[],
                    plan_sha256=None,
                    estimated_fee=None,
                    estimated_net_rr=None,
                    trade_mode="DISABLED",
                ),
                status_code=422,
            )

    @app.post("/v1/ai/runs")
    def post_ai_run(request: Request, payload: AIRunRequest):
        scopes = authenticate(request, "ai_advisory")
        if payload.stream:
            return StreamingResponse(
                app.state.ai_runtime.stream_run_sse(
                    prompt=payload.prompt,
                    scopes=scopes,
                    episode_id=payload.episode_id,
                    symbol=payload.symbol,
                ),
                media_type="text/event-stream",
                headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
            )
        result, _ = app.state.ai_runtime.run(
            prompt=payload.prompt,
            scopes=scopes,
            episode_id=payload.episode_id,
            symbol=payload.symbol,
        )
        return result

    @app.get("/v1/ai/memory")
    def get_ai_memory(
        request: Request,
        symbol: str | None = Query(None),
        keywords: str = Query(""),
        limit: int = Query(20, ge=1, le=50),
    ):
        scopes = authenticate(request, "ai_advisory")
        if "private_read" not in scopes:
            raise AuthError(403, "PRIVATE_READ_REQUIRED")
        items = StructuredMemory(app.state.store).retrieve_personal_memory(
            now_ms=app.state.now(),
            keywords=keywords,
            symbol=symbol,
            limit=limit,
            fenced=False,
        )
        return envelope(["terminal_app"], app.state.now(), memories=items)

    @app.post("/v1/ai/memory")
    def post_ai_memory(request: Request, payload: PersonalMemoryRequest):
        scopes = authenticate(request, "ai_advisory")
        if "private_read" not in scopes:
            raise AuthError(403, "PRIVATE_READ_REQUIRED")
        if not payload.owner_approved:
            return JSONResponse(
                envelope(
                    ["terminal_app"],
                    app.state.now(),
                    status="UNAVAILABLE",
                    reason="OWNER_APPROVAL_REQUIRED",
                ),
                status_code=403,
            )
        try:
            saved = StructuredMemory(app.state.store).save_personal_memory(
                memory_id=payload.memory_id,
                category=payload.category,
                lesson=payload.lesson,
                now_ms=app.state.now(),
                owner_approved=payload.owner_approved,
                symbol=payload.symbol,
                tags=payload.tags,
                error_pattern=payload.error_pattern,
                linked_episode_id=payload.linked_episode_id,
                linked_journal_id=payload.linked_journal_id,
                origin=payload.origin,
                expires_ms=payload.expires_ms,
            )
        except ValueError as exc:
            return JSONResponse(
                envelope(["terminal_app"], app.state.now(), status="UNAVAILABLE", reason=str(exc)),
                status_code=422,
            )
        return envelope(["terminal_app"], app.state.now(), memory=saved)

    @app.get("/v1/attribution")
    def get_attribution(
        request: Request,
        symbol: str | None = Query(None),
        episode_id: str | None = Query(None),
    ):
        authenticate(request, "private_read")
        if symbol is not None and symbol not in config.symbols:
            return JSONResponse(envelope([], reason="INVALID_SYMBOL"), status_code=422)
        if episode_id is not None and len(episode_id) > 128:
            return JSONResponse(envelope([], reason="INVALID_EPISODE"), status_code=422)
        return attribution.attribution(
            config,
            app.state.store,
            app.state.now(),
            symbol=symbol,
            episode_id=episode_id,
        )

    @app.get("/v1/events")
    async def stream(request: Request):
        scopes = authenticate(request, "public_read")
        return StreamingResponse(
            events(request, scopes, request.headers.get("Last-Event-ID")),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
        )

    return app


def main():
    parser = argparse.ArgumentParser(description="QUANT loopback-only API")
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--origin", action="append", default=[])
    parser.add_argument("--symbol", action="append")
    parser.add_argument("--build-pin", default="UNKNOWN")
    parser.add_argument("--private-approval-sha256")
    parser.add_argument("--private-approval-not-before-ms", type=int, default=0)
    parser.add_argument("--private-approval-expires-ms", type=int, default=0)
    args = parser.parse_args()
    options = {"symbols": tuple(args.symbol)} if args.symbol else {}
    config = Config(
        args.state_root,
        bind=args.host,
        port=args.port,
        origins=ORIGINS + tuple(args.origin),
        build_pin=args.build_pin,
        private_approval_sha256=args.private_approval_sha256,
        private_approval_not_before_ms=args.private_approval_not_before_ms,
        private_approval_expires_ms=args.private_approval_expires_ms,
        **options,
    )
    import uvicorn

    uvicorn.run(create_app(config), host=config.bind, port=config.port, access_log=False)
