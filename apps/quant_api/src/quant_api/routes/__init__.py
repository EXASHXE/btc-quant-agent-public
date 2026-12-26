"""Modular FastAPI route routers for QUANT API."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI

from .ai import router as ai_router
from .auth import router as auth_router
from .execution import router as execution_router
from .market import router as market_router
from .ops import router as ops_router
from .sse import router as sse_router

API_ROUTERS: tuple[APIRouter, ...] = (
    auth_router,
    ops_router,
    market_router,
    execution_router,
    ai_router,
    sse_router,
)


def register_routes(app: FastAPI) -> None:
    """Attach all domain routers to the FastAPI application."""
    for router in API_ROUTERS:
        app.include_router(router)


__all__ = [
    "API_ROUTERS",
    "ai_router",
    "auth_router",
    "execution_router",
    "market_router",
    "ops_router",
    "register_routes",
    "sse_router",
]
