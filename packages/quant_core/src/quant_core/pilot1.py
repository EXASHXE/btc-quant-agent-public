"""Frozen J2 dual-clock strategy. All price inputs are completed UTC perpetual bars."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from decimal import Decimal as D
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
from types import MappingProxyType

from .execution_kernel.contracts import exact_decimal
from .execution_kernel.filters import (
    EffectiveFilterSpec,
    FilterResolutionError,
    parse_exchange_info_fixture,
    quantize_stop_adverse,
    resolve_effective_filter,
)
from .strategy_contracts import PILOT_CHALLENGER as CHALLENGER
from .strategy_contracts import PILOT_PRIMARY as PRIMARY
from .strategy_contracts import require_contract
from .strategy_v2 import (
    BarV2,
    CrossAssetFrameV2,
    DataRequirementsV2,
    ExecutionPolicyHint,
    ExitPolicySpec,
    ModelArtifactSpec,
    PositionLifecycleView,
    StrategyDecisionV2,
    StrategySpecV2,
    StrategyStateV2,
    parse_strict_decimal,
)

SLEEVE_CAP = D(".0525")
COMBINED_CAP = D(".0875")
NET_CAP = D(".0525")
LEVERAGE = D(5)
SYNC = D(".0175")
ISOLATED = D(".00875")
SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
HOUR = 3_600_000
STEP = 300_000
POST_DEV = 1777334400000
CARRY = "FROZEN_2026_01_01_CARRY_FORWARD"
J2_SHA = "eb53757c330381f4001a8e2b3ce818fa8335e05dbfa4b4a20a4bf5021a98378b"
# Columns in SYMBOLS order, followed by the joint R threshold (absent during warm-up).
FOLDS = (
    (1648771200000, "0.5138658763473056", "0.5343592488182574", "0.5343930899863062", None),
    (1656633600000, "0.47403306486958446", "0.4867871928239344", "0.49354849967931536", None),
    (1672531200000, "0.4757575188845644", "0.526275836438375", "0.4900894436498528", None),
    (
        1704067200000,
        "0.48445683715839044",
        "0.5113541241862581",
        "0.5018505617360866",
        "0.7282551757502973",
    ),
    (
        1735689600000,
        "0.475834114717108",
        "0.4915385115268987",
        "0.5003230019802036",
        "0.7787414233411364",
    ),
    (
        1767225600000,
        "0.48019936927337403",
        "0.48449982041614875",
        "0.4985436207192796",
        "0.7866785967796182",
    ),
)
THRESHOLDS = ModelArtifactSpec.build(
    artifact_id="PILOT1_J2_2026_01_01",
    model_kind="THRESHOLD_TABLE",
    feature_schema_version="1",
    feature_names=(*SYMBOLS, "thr_any_hi_q89"),
    threshold_rules=[
        {"rule_id": name, "feature": name, "op": "ge", "value": value}
        for name, value in zip((*SYMBOLS, "thr_any_hi_q89"), FOLDS[-1][1:], strict=True)
    ],
    blinding_invariants={
        "candidate_sha256": J2_SHA,
        "regime": CARRY,
        "from_ms": POST_DEV,
        "fold_start_ms": FOLDS[-1][0],
        "refit": False,
        "holdout_access": False,
    },
)
TAKER = ExecutionPolicyHint("TAKER")
NATIVE_TICK = MappingProxyType({"BTCUSDT": D(".01"), "ETHUSDT": D(".01"), "SOLUSDT": D(".001")})


def thresholds_at(cycle_ms):
    if cycle_ms >= POST_DEV:
        return CARRY, {r["feature"]: r["value"] for r in THRESHOLDS.threshold_rules}
    for boundary, *values in reversed(FOLDS):
        if cycle_ms >= boundary:
            return f"DEV_{boundary}", {
                k: D(v) for k, v in zip((*SYMBOLS, "thr_any_hi_q89"), values, strict=True) if v
            }
    return "WARMUP", {}


def exit_policy(symbol):
    cap = 24 if symbol == "ETHUSDT" else 72
    return ExitPolicySpec(
        "X3" if cap == 24 else "X3_PROT",
        False,
        max_hold_bars=cap * 12,
        params={
            "cap_hours": cap,
            "x3_checkpoints_hours": tuple(range(4, cap, 4)),
            "protect_after_hours": 24 if cap == 72 else None,
            "trail_atr_mult": "1.5",
        },
    )


@exact_decimal
def wilder_series(bars):
    """ATR at each completed 4h close. A bounded frame can carry its first bar's causal ATR."""
    result = []
    seed = []
    atr = None
    prev = None
    for bar in bars:
        if prev is None or prev.end_ms != bar.open_ms:
            seed.clear()
            atr = (
                parse_strict_decimal(
                    bar.source.get("wilder_atr_14"), "atr", allow_none=True, nonnegative=True
                )
                if prev is None
                else None
            )
        else:
            tr = max(bar.high - bar.low, abs(bar.high - prev.close), abs(bar.low - prev.close))
            if atr is None:
                seed.append(tr)
                if len(seed) == 14:
                    atr = sum(seed) / 14
            else:
                atr = (13 * atr + tr) / 14
        result.append(atr)
        prev = bar
    return result


def _rank(values):
    return D(sum(v <= values[-1] for v in values)) / len(values)


def _vol(returns):
    mean = sum(returns) / len(returns)
    return (sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)).sqrt()


@exact_decimal
def compression(hourly, atr_pcts):
    """Prior snapshot only. BB uses population variance, RV uses sample log variance."""
    if len(hourly) < 79 or len(atr_pcts) < 60:
        return None
    closes = [bar.close for bar in hourly[-79:]]
    returns = [(b / a).ln() for a, b in pairwise(closes[-61:])]
    long = _vol(returns)
    if not long:
        return None
    widths = []
    for i in range(60):
        win = closes[i : i + 20]
        mean = sum(win) / 20
        widths.append(4 * (sum((x - mean) ** 2 for x in win) / 20).sqrt() / mean)
    rv = _vol(returns[-6:]) / long
    return (max(D(0), 1 - rv / D("1.5")) + (1 - _rank(widths)) + (1 - _rank(atr_pcts[-180:]))) / 3


def _valid(bars, period, end):
    return bool(bars) and all(
        isinstance(b, BarV2)
        and b.end_ms == end - period * i
        and b.open_ms == b.end_ms - period
        and b.source.get("finality", "COMPLETE") == "COMPLETE"
        for i, b in enumerate(reversed(bars))
    )


@exact_decimal
def breakout(frame, symbol, threshold):
    """Count signals before any busy-symbol, capacity or allocation checks."""
    bars = frame.bars.get(symbol, {})
    four = bars.get("4h", ())
    now = frame.bar_cutoff_ms
    if len(four) < 15 or not _valid(four[-15:], 4 * HOUR, now):
        return None
    if any(
        not isinstance(b, BarV2)
        or b.end_ms % (4 * HOUR)
        or b.end_ms - b.open_ms != 4 * HOUR
        or b.source.get("finality", "COMPLETE") != "COMPLETE"
        for b in four[:-15]
    ):
        return None
    last = four[-1]
    high = max(b.high for b in four[-13:-1])
    low = min(b.low for b in four[-13:-1])
    side = 1 if last.close > high else -1 if last.close < low else 0
    if not side:
        return None
    hours = [b for b in bars.get("1h", ()) if b.end_ms <= last.open_ms][-79:]
    if not _valid(hours, HOUR, last.open_ms):
        return None
    atr = wilder_series(four)
    if not atr[-1] or not atr[-2]:
        return None
    pcts = [v / b.close for v, b in zip(atr[:-1], four[:-1]) if v]
    score = compression(hours, pcts)
    if score is None or score < threshold:
        return None
    wick = last.high - last.close if side == 1 else last.close - last.low
    body = last.close - last.open
    span = last.high - last.low
    return {
        "side": side,
        "origin_ms": now,
        "signal_close": str(last.close),
        "atr": str(atr[-1]),
        "channel_high": str(high),
        "channel_low": str(low),
        "previous": str(last.close),
        "rejection": wick > abs(body),
        "r": (side * body - wick) / span if span else None,
    }


def risk_target(count, values, threshold):
    uplift = (
        threshold is not None
        and count >= 2
        and len(values) == count
        and all(r is not None and r.is_finite() for r in values)
        and max(values) >= threshold
    )
    base = SYNC if count >= 2 else ISOLATED
    return (min(base * D("1.25"), D("0.025")) if uplift else base), uplift


def _exit(payload, position, policy, now, close):
    age = now - payload["origin_ms"]
    params = policy.params
    if age >= params["cap_hours"] * HOUR:
        return "TIME"
    side = payload["side"]
    x3 = False
    if age > 0 and age % (4 * HOUR) == 0:
        x3 = (
            age // HOUR in params["x3_checkpoints_hours"]
            and side * (close - D(payload["signal_close"])) <= 0
            and side * (close - D(payload["previous"])) <= 0
        )
        payload["previous"] = str(close)
    if policy.policy_kind == "X3_PROT" and age >= 24 * HOUR:
        best = (max if side == 1 else min)(close, D(payload.get("best", str(close))))
        payload["best"] = str(best)
        if age > 24 * HOUR:
            floor = side * (close - position.entry_vwap) <= 0
            trail = side * (best - close) >= D("1.5") * D(payload["atr"])
            if floor or trail:
                return (
                    "X3P_FLOOR_TRAIL" if floor and trail else "X3P_FLOOR" if floor else "X3P_TRAIL"
                )
    return f"X3_INVAL_{age // HOUR}H" if x3 else None


class ExchangeInfoFilterResolver:
    """A local snapshot of verified trading filters, valid for a bounded time."""

    def __init__(self, *, ttl_ms: int):
        require_contract(type(ttl_ms) is int and ttl_ms > 0, "INVALID_FILTER_TTL")
        self.ttl_ms = ttl_ms
        self._snapshot = (None, {})

    def refresh(self, payload, snapshot_ms: int) -> None:
        self._snapshot = (None, {})
        rows = payload.get("symbols") if isinstance(payload, Mapping) else None
        require_contract(isinstance(rows, list), "INVALID_EXCHANGE_INFO")
        specs: dict[str, EffectiveFilterSpec] = {}
        for symbol in SYMBOLS:
            matches = [r for r in rows if isinstance(r, Mapping) and r.get("symbol") == symbol]
            if len(matches) != 1 or matches[0].get("status") != "TRADING":
                continue
            try:
                specs.update(parse_exchange_info_fixture(
                    {"symbols": matches}, snapshot_ms=snapshot_ms,
                    source_note="public USD-M /fapi/v1/exchangeInfo",
                ))
            except FilterResolutionError:
                continue
        self._snapshot = (snapshot_ms, specs)

    def __call__(self, symbol: str, ts_ms: int) -> EffectiveFilterSpec | None:
        snapshot_ms, specs = self._snapshot
        if snapshot_ms is None or not 0 <= ts_ms - snapshot_ms < self.ttl_ms:
            return None
        return specs.get(symbol)


class PilotStrategy:
    def __init__(
        self, strategy_id,
        filter_resolver: Callable[[str, int], EffectiveFilterSpec | None] | None = None,
    ):
        self.filter_resolver = resolve_effective_filter if filter_resolver is None else filter_resolver
        require_contract(strategy_id in (PRIMARY, CHALLENGER), "UNKNOWN_PILOT_STRATEGY")
        self.paper = strategy_id == PRIMARY
        self.spec_v2 = StrategySpecV2(
            strategy_id,
            "1.0",
            {
                "paper": self.paper,
                "variant": "PORT_MOD_175+BATCH+SOL_SUB",
                "folds": FOLDS,
                "risk_tier": {
                    "sync_risk": SYNC,
                    "isolated_risk": ISOLATED,
                    "sleeve_a_gross_cap": SLEEVE_CAP,
                    "combined_ab_gross_cap": COMBINED_CAP,
                    "net_same_dir_cap": NET_CAP,
                    "max_gross_leverage": LEVERAGE,
                },
                "daily_loss": "D0",
                "execution_profile": "TAKER",
                "daily_loss_enabled": False,
                "maker": False,
                "exit_map": {a: exit_policy(a).to_canonical_dict() for a in SYMBOLS},
                "callbacks": () if self.paper else ("CLK_R_ANY_HI_UNI125", "E_EXACT_T_PLUS_5M"),
            },
            DataRequirementsV2(
                SYMBOLS, ("5m", "1h", "4h"), {"5m": 2, "1h": 83, "4h": 195}, "4h", "5m"
            ),
            "ELIGIBLE_ALLOWED" if self.paper else "SHADOW_ONLY",
            sha256(Path(__file__).read_text(encoding="utf8").encode()).hexdigest(),
            {"candidate": J2_SHA},
            model_artifact_sha256=THRESHOLDS.artifact_sha256,
            default_execution_hint=TAKER,
        )
        self.digest = self.spec_v2.spec_sha256

    def initial_state(self, symbol, cycle_ms):
        spec = self.spec_v2
        return StrategyStateV2(spec.strategy_id, spec.version, self.digest, symbol, 1, cycle_ms)

    def raw_batch(self, frame):
        _, table = thresholds_at(frame.cycle_ms)
        if not table or frame.bar_cutoff_ms % (4 * HOUR):
            return {}
        return {
            a: signal
            for a in SYMBOLS
            if a in frame.symbols
            and (a not in frame.availability_mask or frame.is_available(a))
            and (signal := breakout(frame, a, table[a]))
        }

    @exact_decimal
    def evaluate_v2(
        self,
        frame: CrossAssetFrameV2,
        symbol: str,
        *,
        state: StrategyStateV2 | None = None,
        position: PositionLifecycleView | None = None,
    ) -> StrategyDecisionV2:
        now = frame.bar_cutoff_ms
        require_contract(symbol in SYMBOLS and symbol in frame.symbols, "INVALID_PILOT_SYMBOL")
        state = state or self.initial_state(symbol, frame.cycle_ms)
        require_contract(
            state.symbol == symbol
            and state.spec_sha256 == self.digest
            and state.strategy_id == self.spec_v2.strategy_id
            and state.strategy_version == self.spec_v2.version
            and state.updated_ms <= frame.cycle_ms,
            "INVALID_PILOT_STATE",
        )
        regime, table = thresholds_at(frame.cycle_ms)
        policy = exit_policy(symbol)
        p = dict(state.payload)
        meta = {"threshold_regime": regime, "artifact_sha256": THRESHOLDS.artifact_sha256}

        def emit(kind="NO_ACTION", reason=None, **kwargs):
            info = {
                k: p[k]
                for k in ("origin_ms", "uplift", "atr", "native_tick", "tick_size")
                if k in p
            }
            if p:
                kwargs.update(
                    episode_id=f"{state.strategy_id}:{symbol}:{p['origin_ms']}",
                    direction="LONG" if p["side"] == 1 else "SHORT",
                    batch_sync_count=p["batch_sync_count"],
                )
            if reason:
                info["reason"] = reason
            return StrategyDecisionV2(
                kind,
                symbol,
                filter_meta={**meta, **info},
                exit_policy=policy,
                execution_hint=TAKER,
                reasons=(reason,) if reason else (),
                next_state=state.with_payload(p, updated_ms=frame.cycle_ms),
                **kwargs,
            )

        if p.get("pending_confirmation") and now > p["origin_ms"] + STEP:
            p.pop("pending_confirmation")
            return emit(reason="E_WAIT_EXPIRED")
        if position is not None or p.get("pending_confirmation"):
            bars = frame.bars.get(symbol, {}).get("5m", ())[-1:]
            if now % STEP or not _valid(bars, STEP, now):
                return emit(reason="MISSING_COMPLETED_5M")
            b = bars[-1]
            if position is not None:
                require_contract(
                    p
                    and not p.get("pending_confirmation")
                    and position.symbol == symbol
                    and position.as_of_ms <= now
                    and position.opened_ms >= p["origin_ms"]
                    and position.side == ("LONG" if p["side"] == 1 else "SHORT"),
                    "POSITION_STATE_MISMATCH",
                )
                reason = _exit(p, position, policy, now, b.close)
                return emit("EXIT_INTENT" if reason else "NO_ACTION", reason)
            due = p["origin_ms"] + STEP
            if now < due:
                return emit("DEFER", expiry_ms=due)
            p.pop("pending_confirmation")
            side = p["side"]
            stop = D(p["stop"])
            adverse = b.low if side == 1 else b.high
            channel = D(p["channel_high"] if side == 1 else p["channel_low"])
            if side * (adverse - stop) <= 0:
                return emit(reason="E_WAIT_STOP_CROSSED")
            if side * (b.close - channel) <= 0:
                return emit(reason="E_WAIT_CHANNEL_REENTRY")
            return emit(
                "ENTRY_INTENT",
                "E_CONFIRMED_5M",
                entry_price=b.close,
                stop_price=stop,
                requested_risk_fraction=D(p["risk"]),
            )

        p = {}
        batch = self.raw_batch(frame)
        if symbol not in batch:
            return emit()
        p = batch[symbol]
        side = p["side"]
        values = [s["r"] for s in batch.values() if s["side"] == side]
        risk, uplift = risk_target(
            len(values), values, None if self.paper else table.get("thr_any_hi_q89")
        )
        eff = self.filter_resolver(symbol, now)
        close = D(p["signal_close"])
        raw = close - side * D("1.5") * D(p["atr"])
        if eff is None or raw <= 0:
            p = {}
            return emit(reason="FILTER_OR_STOP_UNAVAILABLE")
        stop = quantize_stop_adverse(raw, eff.tick_size, side=side)
        if stop <= 0:
            p = {}
            return emit(reason="NONPOSITIVE_STOP")
        p.pop("r")
        p.update(
            batch_sync_count=len(values),
            risk=str(risk),
            uplift=uplift,
            stop=str(stop),
            native_tick=str(NATIVE_TICK[symbol]),
            tick_size=str(eff.tick_size),
        )
        if not self.paper and p["rejection"]:
            p["pending_confirmation"] = True
            return emit(
                "DEFER",
                "E_REJECTION_WAIT_5M",
                expiry_ms=now + STEP,
                stop_price=stop,
                requested_risk_fraction=risk,
            )
        return emit(
            "ENTRY_INTENT", entry_price=close, stop_price=stop, requested_risk_fraction=risk
        )


PILOT_STRATEGIES = MappingProxyType({k: PilotStrategy(k) for k in (PRIMARY, CHALLENGER)})
