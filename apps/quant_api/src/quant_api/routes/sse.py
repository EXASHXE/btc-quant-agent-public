"""Server-Sent Events (SSE) streaming route for QUANT API."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from ..auth import authenticate
from ..streams.sse import events

router = APIRouter(tags=["sse"])


@router.get("/v1/events")
async def stream(request: Request):
    scopes = authenticate(request)
    return StreamingResponse(
        events(request, scopes, request.headers.get("Last-Event-ID")),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
    )
