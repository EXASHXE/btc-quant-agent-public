"""Loopback-only personal QUANT API: thin FastAPI factory, middleware, and CLI entrypoint."""

from __future__ import annotations

import argparse
import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware

from .agent.runtime import AgentRuntime, AIProvider
from .agent.tools import ToolBox
from .auth import AuthError
from .config import ORIGINS, Config
from .execution_store import ExecutionReader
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
from .readers.market import PublicationCache
from .routes import register_routes
from .routes.auth import PairingCodeStore
from .schemas import envelope
from .streams.sse import EventBuffer
from .terminal_store import TerminalStore

if TYPE_CHECKING:
    from .execution_worker import ExecutionWorker

__all__ = [
    "ResponseHeadersMiddleware",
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
) -> FastAPI:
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
    app.state.market_cache = PublicationCache()
    app.state.pairing_store = PairingCodeStore()

    # Starlette 1.x excludes text/event-stream, including the AI stream.
    app.add_middleware(GZipMiddleware, minimum_size=2500, compresslevel=4)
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

    register_routes(app)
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
    parser.add_argument(
        "--pilot-observer", action="store_true", help="Queue commands for the Pilot burn-in worker"
    )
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
            manifest_config_path=(
                args.manifest_config.resolve() if args.manifest_config is not None else None
            ),
            **options,
        )
    except ValueError as exc:
        parser.error(str(exc))

    push_adapter = resolve_cli_push_adapter(config, token_env=args.ntfy_token_env)
    worker = None
    if config.trade_mode == "SIMULATION" and not args.pilot_observer:
        from .execution_worker import ExecutionWorker

        worker = ExecutionWorker(
            config,
            manifest_config=args.manifest_config,
            primary_manifest=args.primary_manifest,
        )
    return config, push_adapter, worker


def main(argv: list[str] | None = None) -> None:
    config, push_adapter, worker = build_cli_runtime(argv)
    import uvicorn

    uvicorn.run(
        create_app(
            config,
            push_adapter=push_adapter,
            execution_worker=worker,
            manifest_config=config.manifest_config_path,
        ),
        host=config.bind,
        port=config.port,
        access_log=False,
    )


if __name__ == "__main__":
    main()
