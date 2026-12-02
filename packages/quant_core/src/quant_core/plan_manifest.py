"""Nominal public collection requests. Wire admission and cache reuse remain separate."""

from dataclasses import dataclass

from quant_transport.routes import (
    DEPTH, FUNDING, FUNDING_LIMIT, FUNDING_WINDOW_MS, INSTRUMENTS, INTERVALS, KLINES,
    OI_HISTORY, OI_LIMIT, OI_PERIOD_MS, Request, SYMBOLS, TIME, parse_symbols,
)

from .normalize import FAST, OBSERVATIONS

WARM_BARS = 32
CLOSE_GRACE_MS = 2000
CANARY = (Request(TIME, {}), Request(INSTRUMENTS, {}))
NOMINAL_CUTOFF_MS = 1_735_689_720_000


def completed_end(frame, cutoff):
    width = INTERVALS[frame]
    return ((cutoff - CLOSE_GRACE_MS) // width) * width


def kline_request(symbol, frame, start, end):
    width = INTERVALS[frame]
    return Request(KLINES, {
        "symbol": symbol, "interval": frame, "limit": (end - start) // width,
        "startTime": start, "endTime": end - width,
    })


def windows(cutoff, symbols):
    for symbol in symbols:
        for frame, width in INTERVALS.items():
            end = completed_end(frame, cutoff)
            yield symbol, frame, end - WARM_BARS * width, end


def observation_request(name, symbol, cutoff):
    route = OBSERVATIONS[name]
    params = {"symbol": symbol}
    if route == FUNDING:
        params.update(limit=FUNDING_LIMIT, startTime=cutoff - FUNDING_WINDOW_MS, endTime=cutoff)
    if route == OI_HISTORY:
        params.update(period="5m", limit=OI_LIMIT, startTime=cutoff - OI_LIMIT * OI_PERIOD_MS, endTime=cutoff)
    if route == DEPTH:
        params["limit"] = 5
    return Request(route, params)


def plan_a(cutoff, symbols=SYMBOLS):
    symbols = parse_symbols(symbols)
    for symbol, frame, start, end in windows(cutoff, symbols):
        yield kline_request(symbol, frame, start, end)
    yield from observation_plan(cutoff, symbols)


def observation_plan(cutoff, symbols):
    for name in ("funding", "oi_history", "ticker", "oi", *FAST):
        for symbol in symbols:
            yield observation_request(name, symbol, cutoff)
    yield Request(TIME, {})


@dataclass(frozen=True, slots=True)
class NominalPlanManifestV1:
    requests: tuple[Request, ...]
    weights: tuple[int, ...]

    @property
    def total_weight(self):
        return sum(self.weights)

    @classmethod
    def for_scope(cls, scope):
        """Validate the full nominal cap, even when cache reuse can reduce actual spend."""
        symbols = scope.symbols
        requests = CANARY if scope.stage == "S2_CANARY" else (*CANARY, *plan_a(NOMINAL_CUTOFF_MS, symbols))
        weights = tuple(request.validate(scope.funding.assumed_debit_d, symbols)[0] for request in requests)
        return cls(requests, weights)
