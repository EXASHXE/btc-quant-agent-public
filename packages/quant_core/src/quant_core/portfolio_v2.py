"""Pure-stdlib ABI-V4 contracts for continuous target-weight portfolio plugins.

Zero third-party dependencies, zero network/filesystem/clock I/O, zero imports
from quant_research, quant_agent_bridge, or quant_transport. Complements
strategy_v2.py without mutating frozen B2 kernels or Gate J1 execution_kernel.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal, localcontext
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from ._strict_json import (
    loads_strict_json_object,
    reject_json_constant,
    reject_json_float,
    unique_object_pairs_hook,
)
from .strategy_contracts import (
    ALL_ALLOWED_FRAMES,
    ALLOWED_CADENCES,
    GOVERNANCE_CEILINGS,
    HOUR_MS,
    StrategyContractError,
    canonical_encode,
    canonical_sha256,
    freeze_value,
    require_contract,
    require_exact_int,
    require_sha256,
    require_strategy_id,
    require_symbol,
    require_version,
)
from .strategy_v2 import (
    ONE,
    ZERO,
    CrossAssetFrameV2,
    ExecutionPolicyHint,
    StrategyStateV2,
    format_canonical_decimal,
    parse_strict_decimal,
)

ABI_V4_VERSION = "V4.0"
PORTFOLIO_STATE_SYMBOL = "PORTFOLIO"
EXOGENOUS_S2_CONTEXT_KEY = "exogenous_s2"

HOURLY_FEATURE_BAR_V2_SCHEMA = "QUANT_HOURLY_FEATURE_BAR_V2"
S2_SNAPSHOT_V2_SCHEMA = "QUANT_S2_SNAPSHOT_V2"
CATASTROPHE_STOP_SPEC_V2_SCHEMA = "QUANT_CATASTROPHE_STOP_SPEC_V2"
EXECUTION_PROFILE_V2_SCHEMA = "QUANT_EXECUTION_PROFILE_V2"
PORTFOLIO_DECISION_V2_SCHEMA = "QUANT_PORTFOLIO_TARGET_DECISION_V2"
CANDIDATE_MANIFEST_V2_SCHEMA = "QUANT_CANDIDATE_MANIFEST_V2"

DEFAULT_MAX_GROSS_LEVERAGE = Decimal("1.85")
HARD_MAX_GROSS_LEVERAGE = Decimal("2.0")
DEFAULT_MAX_LEG_LEVERAGE = Decimal("0.95")
DEFAULT_MIN_NOTIONAL_BUFFER_LIVE = Decimal("1.02")
WEIGHT_QUANT = Decimal("0.000001")
DEFAULT_S2_MAX_STALENESS_MS = 120 * HOUR_MS
HOLD_STRATEGY_IDS: frozenset[str] = frozenset(
    {
        "SP2_ALPHA_SC4_R1B_3M",
        "SP2_ALPHA_SC4",
    }
)
REQUIRED_S2_SERIES_WAVE0: tuple[str, ...] = (
    "qqq",
    "stablecoin_supply",
    "btc_etf_net_flow_musd",
)

_S2_KEY_RE = re.compile(r"\A[a-z][a-z0-9_]{1,63}\Z")
_MODULE_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_.]*(?:\.py)?\Z")
_IDENT_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]{0,63}\Z")

_CATASTROPHE_STOP_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "floor_pct",
        "atr_24h_mult",
        "max_distance_pct",
        "liquidation_safety_fraction",
    }
)
_EXECUTION_PROFILE_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "profile_id",
        "netting_mode",
        "rounding_mode",
        "deadband_abs",
        "deadband_rel",
        "max_gross_leverage",
        "max_leg_leverage",
        "min_notional_aware",
        "step_round_aware",
        "min_notional_buffer",
        "btc_policy",
        "weight_quant",
    }
)
_MANIFEST_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "abi_version",
        "strategy_id",
        "strategy_version",
        "plugin_module",
        "plugin_class",
        "symbols",
        "primary_cadence",
        "active_cadence",
        "warmup_bars",
        "required_s2_series",
        "s2_max_staleness_ms",
        "parameters",
        "execution_profile",
        "catastrophe_stop",
        "governance_ceiling",
        "artifact_sha256",
        "data_pins",
        "spec_sha256",
    }
)


def _reject_json_float(token: str) -> Any:
    reject_json_float(
        token,
        error_factory=lambda tok: StrategyContractError("BINARY_FLOAT_FORBIDDEN", tok),
    )


def _reject_json_constant(token: str) -> Any:
    reject_json_constant(
        token,
        error_factory=lambda tok: StrategyContractError("NON_FINITE_JSON_CONSTANT", tok),
    )


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    return unique_object_pairs_hook(
        pairs,
        error_factory=lambda key: StrategyContractError("DUPLICATE_JSON_KEY", key),
    )


def _loads_strict_json(raw: str) -> Any:
    return loads_strict_json_object(
        raw,
        parse_float=_reject_json_float,
        parse_constant=_reject_json_constant,
        object_pairs_hook=_reject_duplicate_json_keys,
        require_object=False,
        decode_error_factory=lambda exc: StrategyContractError(
            "INVALID_MANIFEST_JSON", str(exc)
        ),
    )


def _require_s2_key(value: object) -> str:
    if type(value) is not str or _S2_KEY_RE.fullmatch(value) is None:
        raise StrategyContractError("INVALID_S2_SERIES_KEY", repr(value))
    return value


@dataclass(frozen=True, slots=True)
class HourlyFeatureBarV2:
    """Pure-Decimal causal 1h OHLCV bar plus microstructure and premium features.

    Duck-type compatible with BarV2 inside CrossAssetFrameV2.bars[symbol]["1h"].
    """

    open_ms: int
    end_ms: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    quote_volume: Decimal = ZERO
    taker_buy_volume: Decimal = ZERO
    taker_sell_volume: Decimal | None = None
    rv_5m: Decimal | None = None
    up_rv_5m: Decimal | None = None
    dn_rv_5m: Decimal | None = None
    prem_mean: Decimal | None = None
    tradable: bool = True
    source: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({"finality": "COMPLETE"})
    )
    schema_version: str = field(default=HOURLY_FEATURE_BAR_V2_SCHEMA, init=False)

    def __post_init__(self) -> None:
        require_exact_int(self.open_ms, "open_ms", minimum=0)
        require_exact_int(self.end_ms, "end_ms", minimum=1)
        require_contract(self.end_ms > self.open_ms, "INVALID_BAR_WINDOW")

        o = parse_strict_decimal(self.open, "open", positive=True)
        h = parse_strict_decimal(self.high, "high", positive=True)
        low_p = parse_strict_decimal(self.low, "low", positive=True)
        c = parse_strict_decimal(self.close, "close", positive=True)
        v = parse_strict_decimal(self.volume, "volume", nonnegative=True)
        qv = parse_strict_decimal(self.quote_volume, "quote_volume", nonnegative=True)
        tbv = parse_strict_decimal(self.taker_buy_volume, "taker_buy_volume", nonnegative=True)
        tsv = parse_strict_decimal(
            self.taker_sell_volume, "taker_sell_volume", allow_none=True, nonnegative=True
        )
        rv = parse_strict_decimal(self.rv_5m, "rv_5m", allow_none=True, nonnegative=True)
        up_rv = parse_strict_decimal(self.up_rv_5m, "up_rv_5m", allow_none=True, nonnegative=True)
        dn_rv = parse_strict_decimal(self.dn_rv_5m, "dn_rv_5m", allow_none=True, nonnegative=True)
        prem = parse_strict_decimal(self.prem_mean, "prem_mean", allow_none=True)
        assert (
            o is not None
            and h is not None
            and low_p is not None
            and c is not None
            and v is not None
            and qv is not None
            and tbv is not None
        )
        require_contract(low_p <= min(o, c) <= max(o, c) <= h, "INVALID_OHLC_ENVELOPE")
        require_contract(type(self.tradable) is bool, "INVALID_BOOLEAN", "tradable")
        require_contract(isinstance(self.source, Mapping), "INVALID_BAR_SOURCE")

        tol = Decimal("1e-8") * max(ONE, v)
        require_contract(
            tbv <= v + tol,
            "INVALID_TAKER_VOLUME_IDENTITY",
            f"taker_buy_volume={tbv}>volume={v}+tol={tol}",
        )
        if tsv is None:
            tsv = max(ZERO, v - tbv)
        else:
            require_contract(
                tsv <= v + tol,
                "INVALID_TAKER_VOLUME_IDENTITY",
                f"taker_sell_volume={tsv}>volume={v}+tol={tol}",
            )
            require_contract(
                abs((tbv + tsv) - v) <= tol,
                "INVALID_TAKER_VOLUME_IDENTITY",
                f"taker_buy_volume={tbv}+taker_sell_volume={tsv}!=volume={v}",
            )
        object.__setattr__(self, "open", o)
        object.__setattr__(self, "high", h)
        object.__setattr__(self, "low", low_p)
        object.__setattr__(self, "close", c)
        object.__setattr__(self, "volume", v)
        object.__setattr__(self, "quote_volume", qv)
        object.__setattr__(self, "taker_buy_volume", tbv)
        object.__setattr__(self, "taker_sell_volume", tsv)
        object.__setattr__(self, "rv_5m", rv)
        object.__setattr__(self, "up_rv_5m", up_rv)
        object.__setattr__(self, "dn_rv_5m", dn_rv)
        object.__setattr__(self, "prem_mean", prem)
        object.__setattr__(self, "source", freeze_value(self.source))

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "open_ms": self.open_ms,
            "end_ms": self.end_ms,
            "open": format_canonical_decimal(self.open),
            "high": format_canonical_decimal(self.high),
            "low": format_canonical_decimal(self.low),
            "close": format_canonical_decimal(self.close),
            "volume": format_canonical_decimal(self.volume),
            "quote_volume": format_canonical_decimal(self.quote_volume),
            "taker_buy_volume": format_canonical_decimal(self.taker_buy_volume),
            "taker_sell_volume": format_canonical_decimal(self.taker_sell_volume),
            "rv_5m": format_canonical_decimal(self.rv_5m),
            "up_rv_5m": format_canonical_decimal(self.up_rv_5m),
            "dn_rv_5m": format_canonical_decimal(self.dn_rv_5m),
            "prem_mean": format_canonical_decimal(self.prem_mean),
            "tradable": self.tradable,
        }


@dataclass(frozen=True, slots=True)
class S2SeriesPointV2:
    """Single verified S2 exogenous observation with P1-R1 fetch provenance."""

    available_ms: int
    fetched_ms: int
    updated_ms: int
    value: Decimal
    source: str = ""

    def __post_init__(self) -> None:
        avail = require_exact_int(self.available_ms, "available_ms", minimum=0)
        fetched = require_exact_int(self.fetched_ms, "fetched_ms", minimum=0)
        updated = require_exact_int(self.updated_ms, "updated_ms", minimum=0)
        require_contract(avail <= fetched <= updated, "S2_PROVENANCE_ORDER_VIOLATION")
        val = parse_strict_decimal(self.value, "value")
        assert val is not None
        require_contract(type(self.source) is str and len(self.source) <= 128, "INVALID_S2_SOURCE")
        object.__setattr__(self, "value", val)

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "available_ms": self.available_ms,
            "fetched_ms": self.fetched_ms,
            "updated_ms": self.updated_ms,
            "value": format_canonical_decimal(self.value),
            "source": self.source,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> S2SeriesPointV2:
        require_contract(isinstance(data, Mapping), "INVALID_S2_POINT")
        return cls(
            available_ms=data["available_ms"],
            fetched_ms=data["fetched_ms"],
            updated_ms=data["updated_ms"],
            value=data["value"],
            source=str(data.get("source", "")),
        )


@dataclass(frozen=True, slots=True)
class S2SnapshotV2:
    """Causal snapshot of verified S2 exogenous series for CrossAssetFrameV2.context."""

    as_of_ms: int
    series: Mapping[str, tuple[S2SeriesPointV2, ...]]
    max_staleness_ms: int = DEFAULT_S2_MAX_STALENESS_MS
    schema_version: str = field(default=S2_SNAPSHOT_V2_SCHEMA, init=False)

    def __post_init__(self) -> None:
        require_exact_int(self.as_of_ms, "as_of_ms", minimum=1)
        require_exact_int(self.max_staleness_ms, "max_staleness_ms", minimum=1)
        require_contract(isinstance(self.series, Mapping), "INVALID_S2_SERIES_MAPPING")
        clean: dict[str, tuple[S2SeriesPointV2, ...]] = {}
        for key, pts in sorted(self.series.items()):
            skey = _require_s2_key(key)
            require_contract(
                isinstance(pts, (tuple, list)), "S2_POINTS_SEQUENCE_REQUIRED", skey
            )
            prev_avail: int | None = None
            parsed_pts: list[S2SeriesPointV2] = []
            for pt in pts:
                item = pt if isinstance(pt, S2SeriesPointV2) else S2SeriesPointV2.from_mapping(pt)
                require_contract(item.available_ms <= self.as_of_ms, "FUTURE_S2_POINT", skey)
                require_contract(
                    item.fetched_ms <= self.as_of_ms,
                    "FUTURE_S2_ACQUISITION_POINT",
                    f"{skey}:fetched_ms={item.fetched_ms}>as_of_ms={self.as_of_ms}",
                )
                if prev_avail is not None:
                    require_contract(item.available_ms > prev_avail, "NON_MONOTONIC_S2_POINTS", skey)
                prev_avail = item.available_ms
                parsed_pts.append(item)
            clean[skey] = tuple(parsed_pts)
        object.__setattr__(self, "series", MappingProxyType(clean))

    def latest_fresh(self, series_key: str, now_ms: int | None = None) -> S2SeriesPointV2 | None:
        """Return latest closed and acquired observation within max_staleness_ms, else None."""
        check_ms = self.as_of_ms if now_ms is None else require_exact_int(now_ms, "now_ms", minimum=1)
        pts = self.series.get(series_key, ())
        latest: S2SeriesPointV2 | None = None
        for pt in pts:
            if pt.available_ms > check_ms:
                break
            if pt.fetched_ms <= check_ms:
                latest = pt
        if latest is None or (check_ms - latest.available_ms) > self.max_staleness_ms:
            return None
        return latest

    def to_context_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "as_of_ms": self.as_of_ms,
            "max_staleness_ms": self.max_staleness_ms,
            "series": {
                k: [pt.to_canonical_dict() for pt in pts]
                for k, pts in sorted(self.series.items())
            },
        }

    @classmethod
    def from_context_payload(cls, raw: Mapping[str, Any] | None) -> S2SnapshotV2 | None:
        if raw is None:
            return None
        require_contract(isinstance(raw, Mapping), "INVALID_S2_CONTEXT")
        payload = raw.get(EXOGENOUS_S2_CONTEXT_KEY, raw)
        if payload is None:
            return None
        require_contract(isinstance(payload, Mapping), "INVALID_S2_PAYLOAD")
        require_contract(
            payload.get("schema_version") == S2_SNAPSHOT_V2_SCHEMA, "INVALID_S2_SCHEMA"
        )
        raw_series = payload.get("series", {})
        require_contract(isinstance(raw_series, Mapping), "INVALID_S2_SERIES_MAPPING")
        return cls(
            as_of_ms=payload["as_of_ms"],
            max_staleness_ms=payload.get("max_staleness_ms", DEFAULT_S2_MAX_STALENESS_MS),
            series={
                k: tuple(S2SeriesPointV2.from_mapping(pt) for pt in pts)
                for k, pts in raw_series.items()
            },
        )


@dataclass(frozen=True, slots=True)
class CatastropheStopSpecV2:
    """Venue-side emergency Algo-SL contract satisfying EXEC-05 with 0-diff normal rebalancing."""

    floor_pct: Decimal = Decimal("0.35")
    atr_24h_mult: Decimal = Decimal("5")
    max_distance_pct: Decimal = Decimal("0.35")
    liquidation_safety_fraction: Decimal = Decimal("0.70")
    schema_version: str = field(default=CATASTROPHE_STOP_SPEC_V2_SCHEMA, init=False)

    def __post_init__(self) -> None:
        floor_p = parse_strict_decimal(self.floor_pct, "floor_pct", positive=True)
        mult = parse_strict_decimal(self.atr_24h_mult, "atr_24h_mult", nonnegative=True)
        max_p = parse_strict_decimal(self.max_distance_pct, "max_distance_pct", positive=True)
        liq_f = parse_strict_decimal(
            self.liquidation_safety_fraction, "liquidation_safety_fraction", positive=True
        )
        assert floor_p is not None and mult is not None and max_p is not None and liq_f is not None
        require_contract(floor_p <= max_p <= Decimal("0.50"), "INVALID_CATASTROPHE_STOP_BOUNDS")
        require_contract(liq_f <= Decimal("0.90"), "INVALID_LIQUIDATION_SAFETY_FRACTION")
        object.__setattr__(self, "floor_pct", floor_p)
        object.__setattr__(self, "atr_24h_mult", mult)
        object.__setattr__(self, "max_distance_pct", max_p)
        object.__setattr__(self, "liquidation_safety_fraction", liq_f)

    def compute_stop_price(
        self,
        *,
        side: int,
        reference_px: Decimal,
        atr_24h: Decimal | None = None,
        leverage: Decimal | None = None,
    ) -> Decimal:
        """Compute deterministic emergency stop price inside isolated liquidation buffer."""
        require_contract(side in (-1, 1), "INVALID_SIDE")
        ref = parse_strict_decimal(reference_px, "reference_px", positive=True)
        atr = parse_strict_decimal(atr_24h, "atr_24h", allow_none=True, nonnegative=True)
        lev = parse_strict_decimal(leverage, "leverage", allow_none=True, positive=True)
        assert ref is not None
        with localcontext() as ctx:
            ctx.prec = 40
            dist_pct = self.floor_pct
            if atr is not None and atr > ZERO:
                dist_pct = max(dist_pct, (atr * self.atr_24h_mult) / ref)
            dist_pct = min(dist_pct, self.max_distance_pct)
            if lev is not None and lev > ONE:
                # Cap distance inside isolated liquidation distance (~1/leverage).
                liq_cap = (ONE / lev) * self.liquidation_safety_fraction
                dist_pct = min(dist_pct, liq_cap)
            require_contract(ZERO < dist_pct < ONE, "INVALID_STOP_DISTANCE")
            stop = ref * (ONE - dist_pct) if side == 1 else ref * (ONE + dist_pct)
            return stop.quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "floor_pct": format_canonical_decimal(self.floor_pct),
            "atr_24h_mult": format_canonical_decimal(self.atr_24h_mult),
            "max_distance_pct": format_canonical_decimal(self.max_distance_pct),
            "liquidation_safety_fraction": format_canonical_decimal(
                self.liquidation_safety_fraction
            ),
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> CatastropheStopSpecV2:
        require_contract(isinstance(data, Mapping), "INVALID_CATASTROPHE_STOP_SPEC")
        unknown = set(data.keys()) - _CATASTROPHE_STOP_ALLOWED_KEYS
        require_contract(not unknown, "UNKNOWN_CATASTROPHE_STOP_KEYS", str(sorted(unknown)))
        if "schema_version" in data:
            require_contract(
                data["schema_version"] == CATASTROPHE_STOP_SPEC_V2_SCHEMA,
                "INVALID_CATASTROPHE_STOP_SCHEMA",
            )
        return cls(
            floor_pct=data.get("floor_pct", "0.35"),
            atr_24h_mult=data.get("atr_24h_mult", "5"),
            max_distance_pct=data.get("max_distance_pct", "0.35"),
            liquidation_safety_fraction=data.get("liquidation_safety_fraction", "0.70"),
        )


@dataclass(frozen=True, slots=True)
class ExecutionProfileSpecV2:
    """Declarative post-netting execution profile shared across Research and Runtime."""

    profile_id: str = "standard_netted_v4"
    netting_mode: str = "unified_net"
    rounding_mode: str = "ROUND_FLOOR"
    deadband_abs: Decimal = Decimal("0.01")
    deadband_rel: Decimal = Decimal("0.12")
    max_gross_leverage: Decimal = DEFAULT_MAX_GROSS_LEVERAGE
    max_leg_leverage: Decimal = DEFAULT_MAX_LEG_LEVERAGE
    min_notional_aware: bool = True
    step_round_aware: bool = True
    min_notional_buffer: Decimal = DEFAULT_MIN_NOTIONAL_BUFFER_LIVE
    btc_policy: str = "allow"
    weight_quant: Decimal = WEIGHT_QUANT
    schema_version: str = field(default=EXECUTION_PROFILE_V2_SCHEMA, init=False)

    def __post_init__(self) -> None:
        require_contract(
            type(self.profile_id) is str and bool(self.profile_id.strip()),
            "INVALID_PROFILE_ID",
        )
        require_contract(self.netting_mode == "unified_net", "UNSUPPORTED_NETTING_MODE")
        require_contract(self.rounding_mode == "ROUND_FLOOR", "ROUND_FLOOR_REQUIRED")
        require_contract(self.btc_policy in ("allow", "exclude"), "INVALID_BTC_POLICY")
        require_contract(type(self.min_notional_aware) is bool, "INVALID_BOOLEAN")
        require_contract(type(self.step_round_aware) is bool, "INVALID_BOOLEAN")

        d_abs = parse_strict_decimal(self.deadband_abs, "deadband_abs", nonnegative=True)
        d_rel = parse_strict_decimal(self.deadband_rel, "deadband_rel", nonnegative=True)
        m_gross = parse_strict_decimal(self.max_gross_leverage, "max_gross_leverage", positive=True)
        m_leg = parse_strict_decimal(self.max_leg_leverage, "max_leg_leverage", positive=True)
        buf = parse_strict_decimal(self.min_notional_buffer, "min_notional_buffer", positive=True)
        wq = parse_strict_decimal(self.weight_quant, "weight_quant", positive=True)
        assert (
            d_abs is not None
            and d_rel is not None
            and m_gross is not None
            and m_leg is not None
            and buf is not None
            and wq is not None
        )
        require_contract(m_gross <= HARD_MAX_GROSS_LEVERAGE, "GROSS_CAP_EXCEEDS_HARD_CEILING")
        require_contract(m_leg <= m_gross, "LEG_CAP_EXCEEDS_GROSS_CAP")
        require_contract(buf >= ONE, "MIN_NOTIONAL_BUFFER_BELOW_ONE")
        require_contract(wq <= Decimal("0.01"), "WEIGHT_QUANT_TOO_COARSE")
        object.__setattr__(self, "deadband_abs", d_abs)
        object.__setattr__(self, "deadband_rel", d_rel)
        object.__setattr__(self, "max_gross_leverage", m_gross)
        object.__setattr__(self, "max_leg_leverage", m_leg)
        object.__setattr__(self, "min_notional_buffer", buf)
        object.__setattr__(self, "weight_quant", wq)

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "profile_id": self.profile_id,
            "netting_mode": self.netting_mode,
            "rounding_mode": self.rounding_mode,
            "deadband_abs": format_canonical_decimal(self.deadband_abs),
            "deadband_rel": format_canonical_decimal(self.deadband_rel),
            "max_gross_leverage": format_canonical_decimal(self.max_gross_leverage),
            "max_leg_leverage": format_canonical_decimal(self.max_leg_leverage),
            "min_notional_aware": self.min_notional_aware,
            "step_round_aware": self.step_round_aware,
            "min_notional_buffer": format_canonical_decimal(self.min_notional_buffer),
            "btc_policy": self.btc_policy,
            "weight_quant": format_canonical_decimal(self.weight_quant),
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> ExecutionProfileSpecV2:
        require_contract(isinstance(data, Mapping), "INVALID_EXECUTION_PROFILE")
        unknown = set(data.keys()) - _EXECUTION_PROFILE_ALLOWED_KEYS
        require_contract(not unknown, "UNKNOWN_EXECUTION_PROFILE_KEYS", str(sorted(unknown)))
        if "schema_version" in data:
            require_contract(
                data["schema_version"] == EXECUTION_PROFILE_V2_SCHEMA,
                "INVALID_EXECUTION_PROFILE_SCHEMA",
            )
        return cls(
            profile_id=data.get("profile_id", "standard_netted_v4"),
            netting_mode=data.get("netting_mode", "unified_net"),
            rounding_mode=data.get("rounding_mode", "ROUND_FLOOR"),
            deadband_abs=data.get("deadband_abs", "0.01"),
            deadband_rel=data.get("deadband_rel", "0.12"),
            max_gross_leverage=data.get("max_gross_leverage", "1.85"),
            max_leg_leverage=data.get("max_leg_leverage", "0.95"),
            min_notional_aware=data.get("min_notional_aware", True),
            step_round_aware=data.get("step_round_aware", True),
            min_notional_buffer=data.get("min_notional_buffer", "1.02"),
            btc_policy=data.get("btc_policy", "allow"),
            weight_quant=data.get("weight_quant", "0.000001"),
        )


def quantize_portfolio_weights_down(
    raw_weights: Mapping[str, Decimal | str | int],
    *,
    max_leg_leverage: Decimal = DEFAULT_MAX_LEG_LEVERAGE,
    max_gross_leverage: Decimal = DEFAULT_MAX_GROSS_LEVERAGE,
    weight_quant: Decimal = WEIGHT_QUANT,
) -> dict[str, Decimal]:
    """Enforce zero-tolerance leg and gross caps via downward quantization (closes G1_EPS)."""
    m_leg = parse_strict_decimal(max_leg_leverage, "max_leg_leverage", positive=True)
    m_gross = parse_strict_decimal(max_gross_leverage, "max_gross_leverage", positive=True)
    wq = parse_strict_decimal(weight_quant, "weight_quant", positive=True)
    assert m_leg is not None and m_gross is not None and wq is not None
    require_contract(m_gross <= HARD_MAX_GROSS_LEVERAGE, "GROSS_CAP_EXCEEDS_HARD_CEILING")
    require_contract(m_leg <= m_gross, "LEG_CAP_EXCEEDS_GROSS_CAP")

    clipped: dict[str, Decimal] = {}
    with localcontext() as ctx:
        ctx.prec = 40
        for sym, raw_val in sorted(raw_weights.items()):
            s = require_symbol(sym)
            w = parse_strict_decimal(raw_val, f"weights[{s}]")
            assert w is not None
            if w > m_leg:
                w = m_leg
            elif w < -m_leg:
                w = -m_leg
            clipped[s] = w

        gross = sum((abs(w) for w in clipped.values()), ZERO)
        if gross > m_gross:
            scale = m_gross / gross
            for s, val in list(clipped.items()):
                clipped[s] = val * scale

        quantized: dict[str, Decimal] = {}
        for s, w in clipped.items():
            # ROUND_DOWN truncates strictly toward zero, never increasing |w|.
            q = (w / wq).to_integral_value(rounding=ROUND_DOWN) * wq
            quantized[s] = ZERO if q == ZERO else q

        # Exact deterministic trim if max_gross itself is not a multiple of weight_quant.
        while sum((abs(w) for w in quantized.values()), ZERO) > m_gross:
            largest = max(quantized, key=lambda k: (abs(quantized[k]), k))
            cur = quantized[largest]
            if abs(cur) <= wq:
                quantized[largest] = ZERO
            else:
                quantized[largest] = cur - wq if cur > ZERO else cur + wq
    return quantized


@dataclass(frozen=True, slots=True)
class PortfolioTargetDecisionV2:
    """Zero-tolerance multi-asset target-weight decision emitted by PortfolioPluginV2."""

    strategy_id: str
    strategy_version: str
    spec_sha256: str
    decision_ms: int
    target_weights: Mapping[str, Decimal]
    max_gross_leverage: Decimal = DEFAULT_MAX_GROSS_LEVERAGE
    max_leg_leverage: Decimal = DEFAULT_MAX_LEG_LEVERAGE
    catastrophe_stops: Mapping[str, Decimal] = field(default_factory=lambda: MappingProxyType({}))
    execution_hint: ExecutionPolicyHint = field(default_factory=lambda: ExecutionPolicyHint("TAKER"))
    next_state: StrategyStateV2 | None = None
    diagnostics: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    schema_version: str = field(default=PORTFOLIO_DECISION_V2_SCHEMA, init=False)

    def __post_init__(self) -> None:
        require_strategy_id(self.strategy_id)
        require_version(self.strategy_version)
        require_sha256(self.spec_sha256, "spec_sha256")
        require_exact_int(self.decision_ms, "decision_ms", minimum=1)
        m_gross = parse_strict_decimal(self.max_gross_leverage, "max_gross_leverage", positive=True)
        m_leg = parse_strict_decimal(self.max_leg_leverage, "max_leg_leverage", positive=True)
        assert m_gross is not None and m_leg is not None
        require_contract(m_gross <= HARD_MAX_GROSS_LEVERAGE, "GROSS_CAP_EXCEEDS_HARD_CEILING")
        require_contract(m_leg <= m_gross, "LEG_CAP_EXCEEDS_GROSS_CAP")

        require_contract(isinstance(self.target_weights, Mapping), "INVALID_TARGET_WEIGHTS")
        clean_w: dict[str, Decimal] = {}
        gross = ZERO
        for sym, val in sorted(self.target_weights.items()):
            s = require_symbol(sym)
            w = parse_strict_decimal(val, f"target_weights[{s}]")
            assert w is not None
            require_contract(abs(w) <= m_leg, "LEG_LEVERAGE_CAP_BREACH", s)
            clean_w[s] = ZERO if w == ZERO else w
            gross += abs(w)
        # Zero-tolerance hard cap (closes P2 G1_EPS).
        require_contract(gross <= m_gross, "GROSS_LEVERAGE_CAP_BREACH", str(gross))

        require_contract(isinstance(self.catastrophe_stops, Mapping), "INVALID_CATASTROPHE_STOPS")
        clean_stops: dict[str, Decimal] = {}
        for sym, stop_val in sorted(self.catastrophe_stops.items()):
            s = require_symbol(sym)
            require_contract(s in clean_w, "UNDECLARED_STOP_SYMBOL", s)
            sp = parse_strict_decimal(stop_val, f"catastrophe_stops[{s}]", positive=True)
            assert sp is not None
            clean_stops[s] = sp

        require_contract(
            isinstance(self.execution_hint, ExecutionPolicyHint), "INVALID_EXECUTION_HINT"
        )
        if self.next_state is not None:
            require_contract(isinstance(self.next_state, StrategyStateV2), "INVALID_NEXT_STATE")
            require_contract(
                self.next_state.symbol == PORTFOLIO_STATE_SYMBOL, "PORTFOLIO_STATE_SYMBOL_MISMATCH"
            )
            require_contract(
                self.next_state.spec_sha256 == self.spec_sha256, "STATE_SPEC_SHA_MISMATCH"
            )
            require_contract(
                self.next_state.updated_ms <= self.decision_ms, "FUTURE_STATE_TIMESTAMP"
            )
        require_contract(isinstance(self.diagnostics, Mapping), "INVALID_DIAGNOSTICS")

        object.__setattr__(self, "max_gross_leverage", m_gross)
        object.__setattr__(self, "max_leg_leverage", m_leg)
        object.__setattr__(self, "target_weights", MappingProxyType(clean_w))
        object.__setattr__(self, "catastrophe_stops", MappingProxyType(clean_stops))
        object.__setattr__(self, "diagnostics", freeze_value(self.diagnostics))

    @property
    def gross_leverage(self) -> Decimal:
        return sum((abs(w) for w in self.target_weights.values()), ZERO)

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "strategy_id": self.strategy_id,
            "strategy_version": self.strategy_version,
            "spec_sha256": self.spec_sha256,
            "decision_ms": self.decision_ms,
            "target_weights": {
                s: format_canonical_decimal(w) for s, w in sorted(self.target_weights.items())
            },
            "max_gross_leverage": format_canonical_decimal(self.max_gross_leverage),
            "max_leg_leverage": format_canonical_decimal(self.max_leg_leverage),
            "catastrophe_stops": {
                s: format_canonical_decimal(p) for s, p in sorted(self.catastrophe_stops.items())
            },
            "execution_hint": self.execution_hint.to_canonical_dict(),
            "next_state_sha256": self.next_state.state_sha256 if self.next_state else None,
            "diagnostics": dict(self.diagnostics),
        }

    @property
    def decision_sha256(self) -> str:
        return canonical_sha256(self.to_canonical_dict())


def _manifest_body(
    *,
    abi_version: str,
    strategy_id: str,
    strategy_version: str,
    plugin_module: str,
    plugin_class: str,
    symbols: tuple[str, ...],
    primary_cadence: str,
    active_cadence: str,
    warmup_bars: Mapping[str, int],
    required_s2_series: tuple[str, ...],
    s2_max_staleness_ms: int,
    parameters: Mapping[str, Any],
    execution_profile: ExecutionProfileSpecV2,
    catastrophe_stop: CatastropheStopSpecV2,
    governance_ceiling: str,
    artifact_sha256: str,
    data_pins: Mapping[str, str],
) -> dict[str, Any]:
    return {
        "schema_version": CANDIDATE_MANIFEST_V2_SCHEMA,
        "abi_version": abi_version,
        "strategy_id": strategy_id,
        "strategy_version": strategy_version,
        "plugin_module": plugin_module,
        "plugin_class": plugin_class,
        "symbols": list(symbols),
        "primary_cadence": primary_cadence,
        "active_cadence": active_cadence,
        "warmup_bars": dict(sorted(warmup_bars.items())),
        "required_s2_series": list(required_s2_series),
        "s2_max_staleness_ms": s2_max_staleness_ms,
        "parameters": dict(parameters),
        "execution_profile": execution_profile.to_canonical_dict(),
        "catastrophe_stop": catastrophe_stop.to_canonical_dict(),
        "governance_ceiling": governance_ceiling,
        "artifact_sha256": artifact_sha256,
        "data_pins": dict(sorted(data_pins.items())),
    }


@dataclass(frozen=True, slots=True)
class CandidateManifestV2:
    """Hash-verified portable strategy manifest emitted by studio.export and loaded by Runtime."""

    strategy_id: str
    strategy_version: str
    plugin_module: str
    symbols: tuple[str, ...]
    warmup_bars: Mapping[str, int]
    parameters: Mapping[str, Any]
    artifact_sha256: str
    spec_sha256: str
    plugin_class: str = "PortfolioPlugin"
    abi_version: str = ABI_V4_VERSION
    primary_cadence: str = "1h"
    active_cadence: str = "5m"
    required_s2_series: tuple[str, ...] = ()
    s2_max_staleness_ms: int = DEFAULT_S2_MAX_STALENESS_MS
    execution_profile: ExecutionProfileSpecV2 = field(default_factory=ExecutionProfileSpecV2)
    catastrophe_stop: CatastropheStopSpecV2 = field(default_factory=CatastropheStopSpecV2)
    governance_ceiling: str = "SHADOW_ONLY"
    data_pins: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    schema_version: str = field(default=CANDIDATE_MANIFEST_V2_SCHEMA, init=False)

    def __post_init__(self) -> None:
        require_contract(self.abi_version == ABI_V4_VERSION, "UNSUPPORTED_ABI_VERSION")
        require_strategy_id(self.strategy_id)
        require_version(self.strategy_version)
        require_contract(
            type(self.plugin_module) is str and _MODULE_RE.fullmatch(self.plugin_module) is not None,
            "INVALID_PLUGIN_MODULE",
        )
        require_contract(
            type(self.plugin_class) is str and _IDENT_RE.fullmatch(self.plugin_class) is not None,
            "INVALID_PLUGIN_CLASS",
        )
        if isinstance(self.symbols, str) or not isinstance(self.symbols, Sequence):
            raise StrategyContractError("INVALID_SYMBOLS")
        syms = tuple(require_symbol(s) for s in self.symbols)
        require_contract(len(syms) > 0 and len(set(syms)) == len(syms), "INVALID_SYMBOLS")
        require_contract(self.primary_cadence in ALLOWED_CADENCES, "INVALID_PRIMARY_CADENCE")
        require_contract(self.active_cadence in ALLOWED_CADENCES, "INVALID_ACTIVE_CADENCE")

        require_contract(isinstance(self.warmup_bars, Mapping) and len(self.warmup_bars) > 0, "INVALID_WARMUP")
        clean_warmup: dict[str, int] = {}
        for frame, count in sorted(self.warmup_bars.items()):
            require_contract(frame in ALL_ALLOWED_FRAMES, "INVALID_WARMUP_FRAME", str(frame))
            clean_warmup[frame] = require_exact_int(count, f"warmup_bars[{frame}]", minimum=1, maximum=100_000)

        if isinstance(self.required_s2_series, str) or not isinstance(self.required_s2_series, Sequence):
            raise StrategyContractError("INVALID_REQUIRED_S2_SERIES")
        s2_req = tuple(_require_s2_key(k) for k in self.required_s2_series)
        require_contract(len(set(s2_req)) == len(s2_req), "DUPLICATE_REQUIRED_S2_SERIES")
        require_exact_int(self.s2_max_staleness_ms, "s2_max_staleness_ms", minimum=1)

        require_contract(isinstance(self.parameters, Mapping), "INVALID_PARAMETERS")
        frozen_params = freeze_value(self.parameters)
        require_contract(
            isinstance(self.execution_profile, ExecutionProfileSpecV2), "INVALID_EXECUTION_PROFILE"
        )
        require_contract(
            isinstance(self.catastrophe_stop, CatastropheStopSpecV2), "INVALID_CATASTROPHE_STOP"
        )
        require_contract(
            self.governance_ceiling in GOVERNANCE_CEILINGS, "INVALID_GOVERNANCE_CEILING"
        )
        require_sha256(self.artifact_sha256, "artifact_sha256")
        require_contract(isinstance(self.data_pins, Mapping), "INVALID_DATA_PINS")
        clean_pins = {
            str(k): require_sha256(v, f"data_pins[{k}]")
            for k, v in sorted(self.data_pins.items())
        }
        require_sha256(self.spec_sha256, "spec_sha256")

        expected = canonical_sha256(
            _manifest_body(
                abi_version=self.abi_version,
                strategy_id=self.strategy_id,
                strategy_version=self.strategy_version,
                plugin_module=self.plugin_module,
                plugin_class=self.plugin_class,
                symbols=syms,
                primary_cadence=self.primary_cadence,
                active_cadence=self.active_cadence,
                warmup_bars=clean_warmup,
                required_s2_series=s2_req,
                s2_max_staleness_ms=self.s2_max_staleness_ms,
                parameters=frozen_params,
                execution_profile=self.execution_profile,
                catastrophe_stop=self.catastrophe_stop,
                governance_ceiling=self.governance_ceiling,
                artifact_sha256=self.artifact_sha256,
                data_pins=clean_pins,
            )
        )
        require_contract(self.spec_sha256 == expected, "MANIFEST_SPEC_SHA256_MISMATCH")

        object.__setattr__(self, "symbols", syms)
        object.__setattr__(self, "warmup_bars", MappingProxyType(clean_warmup))
        object.__setattr__(self, "required_s2_series", s2_req)
        object.__setattr__(self, "parameters", frozen_params)
        object.__setattr__(self, "data_pins", MappingProxyType(clean_pins))

    @classmethod
    def build(
        cls,
        *,
        strategy_id: str,
        strategy_version: str,
        plugin_module: str,
        symbols: Sequence[str],
        warmup_bars: Mapping[str, int],
        parameters: Mapping[str, Any],
        artifact_sha256: str,
        plugin_class: str = "PortfolioPlugin",
        primary_cadence: str = "1h",
        active_cadence: str = "5m",
        required_s2_series: Sequence[str] = (),
        s2_max_staleness_ms: int = DEFAULT_S2_MAX_STALENESS_MS,
        execution_profile: ExecutionProfileSpecV2 | None = None,
        catastrophe_stop: CatastropheStopSpecV2 | None = None,
        governance_ceiling: str = "SHADOW_ONLY",
        data_pins: Mapping[str, str] = (),  # type: ignore[assignment]
    ) -> CandidateManifestV2:
        exec_prof = execution_profile or ExecutionProfileSpecV2()
        cat_stop = catastrophe_stop or CatastropheStopSpecV2()
        syms = tuple(symbols)
        s2_req = tuple(required_s2_series)
        clean_warmup = dict(sorted(warmup_bars.items()))
        clean_pins = dict(sorted(dict(data_pins).items())) if data_pins else {}
        frozen_params = freeze_value(parameters)
        sha = canonical_sha256(
            _manifest_body(
                abi_version=ABI_V4_VERSION,
                strategy_id=strategy_id,
                strategy_version=strategy_version,
                plugin_module=plugin_module,
                plugin_class=plugin_class,
                symbols=syms,
                primary_cadence=primary_cadence,
                active_cadence=active_cadence,
                warmup_bars=clean_warmup,
                required_s2_series=s2_req,
                s2_max_staleness_ms=s2_max_staleness_ms,
                parameters=frozen_params,
                execution_profile=exec_prof,
                catastrophe_stop=cat_stop,
                governance_ceiling=governance_ceiling,
                artifact_sha256=artifact_sha256,
                data_pins=clean_pins,
            )
        )
        return cls(
            strategy_id=strategy_id,
            strategy_version=strategy_version,
            plugin_module=plugin_module,
            plugin_class=plugin_class,
            symbols=syms,
            primary_cadence=primary_cadence,
            active_cadence=active_cadence,
            warmup_bars=clean_warmup,
            required_s2_series=s2_req,
            s2_max_staleness_ms=s2_max_staleness_ms,
            parameters=frozen_params,
            execution_profile=exec_prof,
            catastrophe_stop=cat_stop,
            governance_ceiling=governance_ceiling,
            artifact_sha256=artifact_sha256,
            data_pins=clean_pins,
            spec_sha256=sha,
        )

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            **_manifest_body(
                abi_version=self.abi_version,
                strategy_id=self.strategy_id,
                strategy_version=self.strategy_version,
                plugin_module=self.plugin_module,
                plugin_class=self.plugin_class,
                symbols=self.symbols,
                primary_cadence=self.primary_cadence,
                active_cadence=self.active_cadence,
                warmup_bars=self.warmup_bars,
                required_s2_series=self.required_s2_series,
                s2_max_staleness_ms=self.s2_max_staleness_ms,
                parameters=self.parameters,
                execution_profile=self.execution_profile,
                catastrophe_stop=self.catastrophe_stop,
                governance_ceiling=self.governance_ceiling,
                artifact_sha256=self.artifact_sha256,
                data_pins=self.data_pins,
            ),
            "spec_sha256": self.spec_sha256,
        }

    def to_json(self) -> str:
        return canonical_encode(self.to_canonical_dict())

    @classmethod
    def from_json(cls, raw: str | Mapping[str, Any]) -> CandidateManifestV2:
        data = _loads_strict_json(raw) if isinstance(raw, str) else raw
        require_contract(isinstance(data, Mapping), "INVALID_MANIFEST_JSON")
        unknown = set(data.keys()) - _MANIFEST_ALLOWED_KEYS
        require_contract(not unknown, "UNKNOWN_MANIFEST_KEYS", str(sorted(unknown)))
        require_contract(
            data.get("schema_version") == CANDIDATE_MANIFEST_V2_SCHEMA,
            "INVALID_MANIFEST_SCHEMA",
        )
        for req_key in (
            "abi_version",
            "strategy_id",
            "strategy_version",
            "plugin_module",
            "symbols",
            "warmup_bars",
            "parameters",
            "execution_profile",
            "catastrophe_stop",
            "artifact_sha256",
            "spec_sha256",
        ):
            require_contract(req_key in data, "MISSING_MANIFEST_KEY", req_key)
        return cls(
            abi_version=data["abi_version"],
            strategy_id=data["strategy_id"],
            strategy_version=data["strategy_version"],
            plugin_module=data["plugin_module"],
            plugin_class=data.get("plugin_class", "PortfolioPlugin"),
            symbols=tuple(data["symbols"]),
            primary_cadence=data.get("primary_cadence", "1h"),
            active_cadence=data.get("active_cadence", "5m"),
            warmup_bars=data["warmup_bars"],
            required_s2_series=tuple(data.get("required_s2_series") or ()),
            s2_max_staleness_ms=data.get("s2_max_staleness_ms", DEFAULT_S2_MAX_STALENESS_MS),
            parameters=data["parameters"],
            execution_profile=ExecutionProfileSpecV2.from_mapping(data["execution_profile"]),
            catastrophe_stop=CatastropheStopSpecV2.from_mapping(data["catastrophe_stop"]),
            governance_ceiling=data.get("governance_ceiling", "SHADOW_ONLY"),
            artifact_sha256=data["artifact_sha256"],
            data_pins=data.get("data_pins") or {},
            spec_sha256=data["spec_sha256"],
        )


@runtime_checkable
class PortfolioPluginV2(Protocol):
    """Strategy-agnostic pure-stdlib protocol for continuous target-weight portfolios."""

    @property
    def manifest_v2(self) -> CandidateManifestV2: ...

    def initial_state(self, cycle_ms: int) -> StrategyStateV2: ...

    def evaluate_portfolio_v2(
        self,
        frame: CrossAssetFrameV2,
        *,
        state: StrategyStateV2 | None = None,
        positions: Mapping[str, Decimal] | None = None,
        equity_usdt: Decimal | None = None,
        filter_specs: Mapping[str, Mapping[str, Decimal]] | None = None,
    ) -> PortfolioTargetDecisionV2: ...
