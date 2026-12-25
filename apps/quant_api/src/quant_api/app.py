"""Loopback-only personal QUANT API: REST/SSE, pure trade preview, SIMULATION commands, push receipts, AI & attribution."""

import argparse
import os
import sqlite3
import time
from collections.abc import Mapping
from pathlib import Path

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.datastructures import MutableHeaders
from starlette.middleware.cors import CORSMiddleware

from quant_core.strategy_contracts import canonical_sha256

from .agent.memory import StructuredMemory
from .agent.runtime import AgentRuntime, AIProvider
from .agent.tools import ToolBox
from .auth import AuthError, authenticate, authenticate_principal
from .config import FRAMES, ORIGINS, Config
from .execution_store import ExecutionReader
from .execution_worker import ExecutionWorker
from .pilot1 import PilotRuntime
from .preview import trade_preview
from .push.notifier import PushAdapter, PushNotifier
from .push.ntfy import (
    add_ntfy_cli_args,
    build_push_adapter,
    ntfy_config_kwargs_from_args,
    resolve_cli_push_adapter,
)
from .push.routes import build_push_router
from .readers import attribution, market, opportunities, ops, risk
from .schemas import (
    HIGH_IMPACT_COMMANDS,
    AIRunRequest,
    CommandRequest,
    NotificationReceiptRequest,
    PersonalMemoryRequest,
    Preview,
    envelope,
)
from .streams.sse import EventBuffer, events
from .terminal_store import TerminalStore

__all__ = [
    "build_cli_parser",
    "build_cli_runtime",
    "build_push_adapter",
    "create_app",
    "main",
    "trade_preview",
]


class ResponseHeadersMiddleware:
    """Lightweight response header hygiene without 403-blocking local tools or curl."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def with_headers(message):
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

        await self.app(scope, receive, with_headers)


def create_app(
    config: Config,
    *,
    now=None,
    push_adapter: PushAdapter | None = None,
    max_critical_attempts: int = 3,
    ai_provider: AIProvider | None = None,
    execution_worker: ExecutionWorker | None = None,
    manifest_config=None,
    shadow_tiers_usdt=None,
):
    # Enable interactive /docs and /openapi.json on 127.0.0.1 for personal dev ergonomics.
    app = FastAPI(title="QUANT API", version="2.0.0")
    app.state.config = config
    app.state.now = now or (lambda: time.time_ns() // 1_000_000)
    app.state.store = TerminalStore(config.terminal_db)
    app.state.notifier = PushNotifier(
        app.state.store,
        push_adapter or build_push_adapter(config, store=app.state.store),
        app.state.now,
        max_critical_attempts=max_critical_attempts,
    )
    app.include_router(
        build_push_router(config, app.state.store, app.state.notifier, app.state.now)
    )
    app.state.execution_reader = ExecutionReader(config.execution_db)
    app.state.execution_worker = execution_worker
    app.state.pilot = PilotRuntime(
        config,
        execution_worker,
        manifest_config=manifest_config,
        shadow_tiers_usdt=shadow_tiers_usdt,
    )
    if execution_worker is not None and execution_worker.notifier is None:
        execution_worker.notifier = app.state.notifier
    app.state.toolbox = ToolBox(config, app.state.store, app.state.now)
    app.state.ai_runtime = AgentRuntime(app.state.toolbox, provider=ai_provider)
    app.state.events = EventBuffer()

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(config.origins),
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Last-Event-ID", "X-Idempotency-Key"],
        allow_credentials=False,
    )
    app.add_middleware(ResponseHeadersMiddleware)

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
            trade_mode=config.trade_mode,
            auth_mode=config.auth_mode,
            build_pin=config.build_pin,
            liveness="OK",
            databases={
                name: {k: v for k, v in probe.items() if k != "size_bytes"}
                for name, probe in ops.probes(config).items()
            },
        )

    @app.get("/v1/market")
    def get_market(request: Request):
        authenticate(request)
        return market.panorama(config, app.state.now())

    @app.get("/v1/bars")
    def get_bars(request: Request, symbol: str, frame: str, limit: int = Query(100, ge=1, le=500)):
        authenticate(request)
        if frame not in FRAMES or symbol not in config.symbols:
            return JSONResponse(envelope([], reason="INVALID_SYMBOL_OR_FRAME"), status_code=422)
        return market.bars(config, app.state.now(), symbol, frame, limit)

    @app.get("/v1/opportunities")
    def get_opportunities(request: Request):
        authenticate(request)
        return opportunities.opportunities(config, app.state.now())

    @app.get("/v1/opportunities/{episode_id}")
    def get_opportunity(request: Request, episode_id: str):
        scopes = authenticate(request)
        if len(episode_id) > 128:
            return JSONResponse(envelope([], reason="INVALID_EPISODE"), status_code=422)
        return opportunities.opportunities(
            config, app.state.now(), episode_id, private="private_read" in scopes
        )

    @app.get("/v1/risk")
    def get_risk(request: Request):
        authenticate(request)
        return risk.risk(config, app.state.now())

    @app.get("/v1/execution")
    def get_execution(request: Request, limit: int = Query(50, ge=1, le=200)):
        authenticate(request)
        now_ms = app.state.now()
        portfolio_manifest = ops.active_portfolio_manifest(config, now_ms)
        snap = app.state.execution_reader.read_snapshot(limit=limit)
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
                commands=app.state.store.list_commands(limit=limit),
                pending_user_actions=[],
                execution_lift=app.state.execution_reader.read_execution_lift(),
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
            execution_lift=app.state.execution_reader.read_execution_lift(),
            portfolio_manifest=portfolio_manifest,
        )

    @app.post("/v1/commands")
    def post_command(request: Request, payload: CommandRequest):
        _scopes, principal = authenticate_principal(request)
        now_ms = app.state.now()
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
            created, cmd_record = app.state.store.enqueue_command(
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
                worker_rec = app.state.execution_reader.get_command_execution(
                    cmd_record["idempotency_key"]
                )
                if worker_rec is not None:
                    replay_status = worker_rec["status"]
                    replay_result = worker_rec["result"]
                    app.state.store.update_command_status(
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

        worker: ExecutionWorker | None = app.state.execution_worker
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
            app.state.store.update_command_status(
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

    @app.get("/v1/incidents")
    def get_incidents(request: Request):
        authenticate(request)
        return ops.incidents(config, app.state.now())

    @app.get("/v1/ops")
    def get_ops(request: Request):
        authenticate(request)
        return ops.ops(config, app.state.now(), store=app.state.store)

    @app.get("/v1/notifications")
    def get_notifications(
        request: Request,
        unacknowledged_critical: bool = Query(False),
        limit: int = Query(100, ge=1, le=500),
    ):
        authenticate(request)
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
        _scopes, device_id = authenticate_principal(request)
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
        scopes = authenticate(request)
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
                    trade_mode=config.trade_mode,
                ),
                status_code=422,
            )

    @app.post("/v1/ai/runs")
    def post_ai_run(request: Request, payload: AIRunRequest):
        scopes = authenticate(request)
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
        authenticate(request)
        items = StructuredMemory(app.state.store).retrieve_personal_memory(
            now_ms=app.state.now(),
            keywords=keywords,
            symbol=symbol,
            limit=limit,
        )
        return envelope(["terminal_app"], app.state.now(), memories=items)

    @app.post("/v1/ai/memory")
    def post_ai_memory(request: Request, payload: PersonalMemoryRequest):
        authenticate(request)
        try:
            saved = StructuredMemory(app.state.store).save_personal_memory(
                memory_id=payload.memory_id,
                category=payload.category,
                lesson=payload.lesson,
                now_ms=app.state.now(),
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

    @app.delete("/v1/ai/memory/{memory_id}")
    def delete_ai_memory(request: Request, memory_id: str):
        authenticate(request)
        try:
            revoked = StructuredMemory(app.state.store).revoke_personal_memory(memory_id)
        except ValueError as exc:
            return JSONResponse(
                envelope(["terminal_app"], app.state.now(), status="UNAVAILABLE", reason=str(exc)),
                status_code=422,
            )
        return envelope(["terminal_app"], app.state.now(), memory_id=memory_id, revoked=revoked)

    @app.get("/v1/attribution")
    def get_attribution(
        request: Request,
        symbol: str | None = Query(None),
        episode_id: str | None = Query(None),
        strategy_id: str | None = Query(None),
        reference_tier: str | None = Query(None),
    ):
        authenticate(request)
        if symbol is not None and symbol not in config.symbols:
            return JSONResponse(envelope([], reason="INVALID_SYMBOL"), status_code=422)
        if episode_id is not None and len(episode_id) > 128:
            return JSONResponse(envelope([], reason="INVALID_EPISODE"), status_code=422)
        if strategy_id is not None and len(strategy_id) > 64:
            return JSONResponse(envelope([], reason="INVALID_STRATEGY_ID"), status_code=422)
        return attribution.attribution(
            config,
            app.state.store,
            app.state.now(),
            symbol=symbol,
            episode_id=episode_id,
            strategy_id=strategy_id,
            reference_tier=reference_tier,
        )

    @app.get("/v1/events")
    async def stream(request: Request):
        scopes = authenticate(request)
        return StreamingResponse(
            events(request, scopes, request.headers.get("Last-Event-ID")),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
        )

    return app


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="QUANT loopback-only API")
    parser.add_argument("--state-root", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--origin", action="append", default=[])
    parser.add_argument("--symbol", action="append")
    parser.add_argument("--build-pin", default="UNKNOWN")
    parser.add_argument("--api-token", default=None)
    parser.add_argument(
        "--api-token-env",
        default=None,
        help="Environment variable name holding the Bearer API token (keeps secrets out of argv)",
    )
    parser.add_argument(
        "--require-auth",
        action="store_true",
        help="Require Bearer authentication on all protected endpoints (fail closed without token)",
    )
    parser.add_argument("--trade-mode", default="DISABLED", choices=["DISABLED", "SIMULATION"])
    parser.add_argument("--pilot-observer", action="store_true", help="Queue commands for the Pilot burn-in worker")
    parser.add_argument(
        "--manifest-config",
        type=Path,
        default=None,
        help="Path to declarative active_manifests.json for config-only V4 strategy loading",
    )
    parser.add_argument(
        "--primary-manifest",
        type=Path,
        default=None,
        help="Path to a single CandidateManifestV2 JSON for SIMULATION primary execution",
    )
    add_ntfy_cli_args(parser)
    return parser


def build_cli_runtime(
    argv: list[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[Config, PushAdapter, ExecutionWorker | None]:
    parser = build_cli_parser()
    args = parser.parse_args(argv)
    if args.pilot_observer and args.trade_mode != "SIMULATION":
        parser.error("--pilot-observer requires --trade-mode SIMULATION")
    if args.api_token is not None and args.api_token_env is not None:
        parser.error("Use either --api-token or --api-token-env, not both")

    env_map = os.environ if environ is None else environ
    resolved_token = args.api_token
    if args.api_token_env is not None:
        env_name = args.api_token_env.strip()
        if not env_name or env_name != args.api_token_env:
            parser.error("--api-token-env must be a non-empty environment variable name")
        resolved_token = env_map.get(env_name)
        if resolved_token is None or not resolved_token.strip():
            parser.error(f"Environment variable {env_name} is unset or empty")

    if args.require_auth and (resolved_token is None or not resolved_token.strip()):
        parser.error("--require-auth requires a non-empty token via --api-token-env or --api-token")

    options: dict[str, object] = ntfy_config_kwargs_from_args(args)
    if args.symbol:
        options["symbols"] = tuple(args.symbol)
    try:
        config = Config(
            args.state_root,
            bind=args.host,
            port=args.port,
            origins=ORIGINS + tuple(args.origin),
            build_pin=args.build_pin,
            api_token=resolved_token,
            require_auth=args.require_auth,
            trade_mode=args.trade_mode,
            **options,
        )
    except ValueError as exc:
        parser.error(str(exc))

    push_adapter = resolve_cli_push_adapter(config, token_env=args.ntfy_token_env)
    worker = (
        ExecutionWorker(
            config,
            manifest_config=args.manifest_config,
            primary_manifest=args.primary_manifest,
        )
        if config.trade_mode == "SIMULATION" and not args.pilot_observer
        else None
    )
    return config, push_adapter, worker


def main():
    config, push_adapter, worker = build_cli_runtime()
    import uvicorn

    uvicorn.run(
        create_app(config, push_adapter=push_adapter, execution_worker=worker),
        host=config.bind,
        port=config.port,
        access_log=False,
    )
