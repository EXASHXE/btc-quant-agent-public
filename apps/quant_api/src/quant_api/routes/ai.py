"""AI runs, structured personal memory, and attribution routes."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..agent.memory import StructuredMemory
from ..auth import authenticate
from ..readers import attribution
from ..schemas import AIRunRequest, PersonalMemoryRequest, envelope
from ..stores._sqlite import read_batch

router = APIRouter(tags=["ai"])


@router.post("/v1/ai/runs")
def post_ai_run(request: Request, payload: AIRunRequest):
    scopes = authenticate(request)
    state = request.app.state
    if payload.stream:
        return StreamingResponse(
            state.ai_runtime.stream_run_sse(
                prompt=payload.prompt,
                scopes=scopes,
                episode_id=payload.episode_id,
                symbol=payload.symbol,
            ),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
        )
    result, _ = state.ai_runtime.run(
        prompt=payload.prompt,
        scopes=scopes,
        episode_id=payload.episode_id,
        symbol=payload.symbol,
    )
    return result


@router.get("/v1/ai/memory")
def get_ai_memory(
    request: Request,
    symbol: str | None = Query(None),
    keywords: str = Query(""),
    limit: int = Query(20, ge=1, le=50),
):
    authenticate(request)
    state = request.app.state
    items = StructuredMemory(state.store).retrieve_personal_memory(
        now_ms=state.now(),
        keywords=keywords,
        symbol=symbol,
        limit=limit,
    )
    return envelope(["terminal_app"], state.now(), memories=items)


@router.post("/v1/ai/memory")
def post_ai_memory(request: Request, payload: PersonalMemoryRequest):
    authenticate(request)
    state = request.app.state
    try:
        saved = StructuredMemory(state.store).save_personal_memory(
            memory_id=payload.memory_id,
            category=payload.category,
            lesson=payload.lesson,
            now_ms=state.now(),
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
            envelope(["terminal_app"], state.now(), status="UNAVAILABLE", reason=str(exc)),
            status_code=422,
        )
    return envelope(["terminal_app"], state.now(), memory=saved)


@router.delete("/v1/ai/memory/{memory_id}")
def delete_ai_memory(request: Request, memory_id: str):
    authenticate(request)
    state = request.app.state
    try:
        revoked = StructuredMemory(state.store).revoke_personal_memory(memory_id)
    except ValueError as exc:
        return JSONResponse(
            envelope(["terminal_app"], state.now(), status="UNAVAILABLE", reason=str(exc)),
            status_code=422,
        )
    return envelope(["terminal_app"], state.now(), memory_id=memory_id, revoked=revoked)


@router.get("/v1/attribution")
@read_batch()
def get_attribution(
    request: Request,
    symbol: str | None = Query(None),
    episode_id: str | None = Query(None),
    strategy_id: str | None = Query(None),
    reference_tier: str | None = Query(None),
):
    authenticate(request)
    state = request.app.state
    config = state.config
    if symbol is not None and symbol not in config.symbols:
        return JSONResponse(envelope([], reason="INVALID_SYMBOL"), status_code=422)
    if episode_id is not None and len(episode_id) > 128:
        return JSONResponse(envelope([], reason="INVALID_EPISODE"), status_code=422)
    if strategy_id is not None and len(strategy_id) > 64:
        return JSONResponse(envelope([], reason="INVALID_STRATEGY_ID"), status_code=422)
    return attribution.attribution(
        config,
        state.store,
        state.now(),
        symbol=symbol,
        episode_id=episode_id,
        strategy_id=strategy_id,
        reference_tier=reference_tier,
    )
