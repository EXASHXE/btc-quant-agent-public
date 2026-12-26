"""Market, bars, opportunities, and risk routes for QUANT API."""

from __future__ import annotations

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from ..auth import authenticate
from ..config import FRAMES
from ..readers import market, opportunities, risk
from ..schemas import envelope
from ..stores._sqlite import read_batch

router = APIRouter(tags=["market"])


@router.get("/v1/market")
def get_market(request: Request):
    authenticate(request)
    state = request.app.state
    return market.panorama(state.config, state.now(), cache=state.market_cache)


@router.get("/v1/bars")
def get_bars(request: Request, symbol: str, frame: str, limit: int = Query(100, ge=1, le=500)):
    authenticate(request)
    state = request.app.state
    if frame not in FRAMES or symbol not in state.config.symbols:
        return JSONResponse(envelope([], reason="INVALID_SYMBOL_OR_FRAME"), status_code=422)
    return market.bars(state.config, state.now(), symbol, frame, limit, cache=state.market_cache)


@router.get("/v1/opportunities")
@read_batch()
def get_opportunities(request: Request):
    authenticate(request)
    state = request.app.state
    return opportunities.opportunities(state.config, state.now())


@router.get("/v1/opportunities/{episode_id}")
@read_batch()
def get_opportunity(request: Request, episode_id: str):
    scopes = authenticate(request)
    state = request.app.state
    if len(episode_id) > 128:
        return JSONResponse(envelope([], reason="INVALID_EPISODE"), status_code=422)
    return opportunities.opportunities(
        state.config, state.now(), episode_id, private="private_read" in scopes
    )


@router.get("/v1/risk")
def get_risk(request: Request):
    authenticate(request)
    state = request.app.state
    return risk.risk(state.config, state.now())
