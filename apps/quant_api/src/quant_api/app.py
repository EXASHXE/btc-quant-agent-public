"""Loopback-only application factory and pure trade preview endpoint."""

import argparse
import time
from decimal import Decimal, localcontext
from pathlib import Path

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.datastructures import MutableHeaders
from starlette.middleware.cors import CORSMiddleware

from quant_core.portfolio_risk import InstrumentConstraints, OwnerRiskPolicy, size_position_fixed_r
from quant_core.trade_planner import (
    PositionContextV1,
    SymbolTradingRulesV1,
    normalize_price,
    parse_decimal,
    plan_trade,
)

from .auth import AuthError, authenticate
from .config import FRAMES, ORIGINS, Config
from .readers import market, opportunities, ops, risk
from .schemas import Preview, amount, envelope
from .streams.sse import EventBuffer, events
from .terminal_store import TerminalStore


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


def _net_rr(plan, rules, reference):
    if not plan.valid or not plan.legs or reference is None:
        return None
    entry = plan.legs[0]
    ref = entry.price or normalize_price(reference, rules.tick_size)
    targets = [leg for leg in plan.legs if leg.role == "TP"]
    stop = next((leg for leg in plan.legs if leg.role == "SL"), None)
    if stop is None or not targets or sum(t.quantity for t in targets) != entry.quantity:
        return None
    with localcontext() as ctx:
        ctx.prec = 64
        sign = 1 if entry.side == "BUY" else -1
        entry_fee = plan.estimated_fee
        profit = (
            sum(
                (
                    sign * (t.stop_price - ref) * t.quantity
                    - t.stop_price * t.quantity * rules.taker_fee_rate
                    for t in targets
                ),
                Decimal(0),
            )
            - entry_fee
        )
        loss = (
            sign * (ref - stop.stop_price) * entry.quantity
            + entry_fee
            + stop.stop_price * entry.quantity * rules.taker_fee_rate
        )
        return amount(profit / loss) if loss > 0 else None


def trade_preview(config, now_ms, payload, scopes):
    source = ["client_preview", "quant_core.trade_planner", "quant_core.portfolio_risk"]
    if payload.symbol not in config.symbols:
        return envelope(
            source,
            now_ms,
            valid=False,
            rejection_reasons=["SYMBOL_NOT_ENABLED"],
            legs=[],
            plan_sha256=None,
            estimated_fee=None,
            estimated_net_rr=None,
        )
    if payload.use_account and "private_read" not in scopes:
        raise AuthError(403, "PRIVATE_READ_REQUIRED")
    rules = SymbolTradingRulesV1(symbol=payload.symbol, **payload.rules.model_dump())
    reference = parse_decimal(
        payload.limit_price if payload.order_type == "LIMIT" else payload.reference_price
    )
    stop = parse_decimal(payload.sl_price)
    quantity = parse_decimal(payload.quantity)
    leverage = parse_decimal(payload.leverage)
    # Risk inputs are fractions of equity, matching the Core ABI (e.g. 0.02).
    policy = OwnerRiskPolicy(per_trade_risk_pct=parse_decimal(payload.risk_pct))
    account = positions = orders = position = None
    status = "UNAVAILABLE"
    if payload.use_account:
        status, _, account, positions, orders = risk.snapshot(config, now_ms)
        source.append("account_context")
        if status != "AVAILABLE":
            return envelope(
                source,
                status=status,
                valid=False,
                rejection_reasons=["ACCOUNT_UNAVAILABLE"],
                legs=[],
                plan_sha256=None,
                estimated_fee=None,
                estimated_net_rr=None,
            )
    sizing = size_position_fixed_r(
        account=account,
        positions=positions,
        open_orders=orders,
        symbol=payload.symbol,
        direction="LONG" if payload.side == "BUY" else "SHORT",
        entry_price=normalize_price(reference, rules.tick_size) if reference is not None else None,
        stop_price=normalize_price(stop, rules.tick_size) if stop is not None else None,
        instrument=InstrumentConstraints(
            step_size=rules.step_size,
            tick_size=rules.tick_size,
            min_qty=rules.min_qty,
            min_notional=rules.min_notional,
            max_qty=rules.max_qty,
        ),
        policy=policy,
        now_ms=now_ms,
        instrument_leverage=leverage,
        maintenance_margin_rate=parse_decimal(payload.maintenance_margin_rate),
    )
    reasons = []
    if reference is None or reference <= 0:
        reasons.append("REFERENCE_PRICE_REQUIRED")
    if leverage is not None and not 1 <= leverage <= policy.max_leverage_cap:
        reasons.append("LEVERAGE_OUTSIDE_POLICY")
    if payload.risk_pct is not None and not payload.use_account:
        reasons.append("PRIVATE_ACCOUNT_REQUIRED_FOR_FIXED_R")
    if quantity is None:
        quantity = parse_decimal(sizing.quantity)
        if quantity is None:
            reasons.append(sizing.reason_code)
    if account is not None:
        equity = Decimal(account.total_equity_usdt)
        matching = [p for p in positions if p.symbol == payload.symbol]
        if payload.action == "ADD_POSITION" and len(matching) != 1:
            reasons.append("POSITION_CONTEXT_REQUIRED")
        pos = matching[0] if payload.action == "ADD_POSITION" and len(matching) == 1 else None
        position = PositionContextV1(
            symbol=payload.symbol,
            position_qty=abs(Decimal(pos.position_qty)) if pos else Decimal(0),
            position_side=("LONG" if Decimal(pos.position_qty) > 0 else "SHORT") if pos else None,
            entry_price=pos.entry_price if pos else None,
            mark_price=pos.mark_price if pos else None,
            account_equity_usdt=equity if equity > 0 else None,
            risk_unit_usdt=equity * policy.per_trade_risk_pct if equity > 0 else None,
            position_mode="HEDGE" if pos and pos.side != "BOTH" else "ONE_WAY",
        )
        if sizing.status != "OK":
            reasons.append(sizing.reason_code)
        elif quantity is not None and quantity > Decimal(sizing.quantity):
            reasons.append("QUANTITY_EXCEEDS_FIXED_R")
    elif payload.action == "ADD_POSITION":
        reasons.append("POSITION_CONTEXT_REQUIRED")
    if quantity is None:
        return envelope(
            source,
            now_ms,
            valid=False,
            rejection_reasons=list(dict.fromkeys(reasons)),
            legs=[],
            plan_sha256=None,
            estimated_fee=None,
            estimated_net_rr=None,
            sizing=sizing.to_json_object(),
        )
    plan = plan_trade(
        intent_id=payload.intent_id,
        revision=payload.revision,
        account_scope="preview",
        symbol=payload.symbol,
        action=payload.action,
        side=payload.side,
        order_type=payload.order_type,
        quantity=quantity,
        rules=rules,
        price=payload.limit_price,
        reference_price=reference,
        sl_price=payload.sl_price,
        tp_targets=[t.model_dump() for t in payload.tp_targets],
        position=position,
    )
    data = plan.to_dict()
    data["core_plan_valid"] = plan.valid
    data["valid"] = plan.valid and not reasons
    data["rejection_reasons"] = list(dict.fromkeys([*plan.rejection_reasons, *reasons]))
    data["estimated_net_rr"] = _net_rr(plan, rules, reference) if data["valid"] else None
    data["fee_basis"] = "CORE_ENTRY_FEE; NET_RR_INCLUDES_ASSUMED_TAKER_EXITS"
    data["rules_source"] = "CLIENT_PROVIDED_UNVERIFIED"
    data["sizing"] = sizing.to_json_object()
    data["trade_mode"] = "DISABLED"
    return envelope(source, now_ms, **data)


def create_app(config: Config, *, now=None):
    app = FastAPI(title="QUANT API", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.config = config
    app.state.now = now or (lambda: time.time_ns() // 1_000_000)
    app.state.store = TerminalStore(config.terminal_db)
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
        return ops.ops(config, app.state.now())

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
                ),
                status_code=422,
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
