"""Opt-in, strictly DEFAULT_OFF passive shadow telemetry recorder for Adaptive Router V3-Core.

Wraps Track B R3 ``compare_v2_v3(...)`` to emit deterministic, immutable,
secret-free, float-free JSON-serializable side-by-side V2-vs-V3 parity records
for offline/shadow diagnostics without altering V2 routing, strategy
eligibility, or Frozen B2 (``B2_TREND_SETUP_V1``).

Hard invariants:
- Strictly ``DEFAULT_OFF`` (``DEFAULT_ENABLED = False``): when disabled,
  recording performs zero V3 evaluation, stores zero records, and returns
  ``None``.
- Pure Python stdlib + internal ``quant_core`` dependencies only: zero
  third-party imports, zero network/filesystem/clock I/O.
- Structurally secret-free by construction: only whitelisted enum values,
  validated symbol names, typed numeric metrics, and canonical reason/divergence
  codes enter telemetry records (raw context/credential/identifier blobs are
  never copied).
- Exact ``Decimal`` metrics normalized as strings in canonical JSON (zero
  floats, zero NaN/Inf).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
from types import MappingProxyType
from typing import Any

from .regime_router_v2 import RegimeRouterV2, RegimeRouteV2
from .regime_router_v3 import (
    DEFAULT_REF_NOTIONAL_USDT,
    PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL,
    WARMUP_V3,
    LiquidityModeV3,
    RegimeRouterV3,
    RegimeStateV3,
    RouterComparisonV2V3,
    compare_v2_v3,
)
from .strategy_contracts import (
    StrategyContractError,
    StrategyEvaluationInput,
    _normalize_for_json,
)

SCHEMA_VERSION = "QUANT_REGIME_V3_SHADOW_TELEMETRY_V1"
SUMMARY_SCHEMA_VERSION = "QUANT_REGIME_V3_SHADOW_SUMMARY_V1"

DEFAULT_ENABLED = False
MODE_DISABLED = "DEFAULT_OFF"
MODE_PASSIVE_SHADOW = "PASSIVE_SHADOW_OPT_IN"

NON_AUTHORITATIVE_TAG = "PASSIVE_SHADOW_NON_AUTHORITATIVE_ZERO_ROUTING_IMPACT"
B2_EXEMPTION_TAG = "B2_TREND_SETUP_V1_EXEMPT_FROZEN_CONTROL"
DEFAULT_MAX_RECORDS = 4096


def _require_bool(value: object, field_name: str) -> bool:
    if type(value) is not bool:
        raise StrategyContractError("INVALID_BOOLEAN", field_name)
    return value


def _require_non_negative_int(value: object, field_name: str) -> int:
    if type(value) is not int or value < 0:
        raise StrategyContractError("INVALID_NON_NEGATIVE_INT", field_name)
    return value


def _require_str_tuple(value: object, field_name: str, *, allow_empty_item: bool = False) -> tuple[str, ...]:
    if type(value) is not tuple:
        raise StrategyContractError("INVALID_TUPLE", field_name)
    for item in value:
        if type(item) is not str or (not allow_empty_item and not item):
            raise StrategyContractError("INVALID_TUPLE_ELEMENT", field_name)
    return value


def _require_optional_finite_decimal(value: object, field_name: str) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, Decimal) or not value.is_finite():
        raise StrategyContractError("INVALID_DECIMAL", field_name)
    return value


def _canonical_json_dumps(payload: Mapping[str, Any]) -> str:
    return json.dumps(
        _normalize_for_json(dict(payload)),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _compute_record_digest(payload_without_digest: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json_dumps(payload_without_digest).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ShadowTelemetryConfig:
    """Immutable opt-in configuration for V3-Core passive shadow telemetry.

    ``enabled`` defaults strictly to ``False`` (``DEFAULT_OFF``).
    """

    enabled: bool = DEFAULT_ENABLED
    liquidity_mode: LiquidityModeV3 = LiquidityModeV3.LIVE_L2_STRICT
    ref_notional_usdt: Decimal = DEFAULT_REF_NOTIONAL_USDT
    max_records: int = DEFAULT_MAX_RECORDS

    def __post_init__(self) -> None:
        _require_bool(self.enabled, "enabled")
        if not isinstance(self.liquidity_mode, LiquidityModeV3):
            raise StrategyContractError("INVALID_LIQUIDITY_MODE", repr(self.liquidity_mode))
        if not isinstance(self.ref_notional_usdt, Decimal) or not self.ref_notional_usdt.is_finite():
            raise StrategyContractError("INVALID_DECIMAL", "ref_notional_usdt")
        if self.ref_notional_usdt < Decimal(0):
            raise StrategyContractError("NEGATIVE_REF_NOTIONAL", repr(self.ref_notional_usdt))
        if type(self.max_records) is not int or self.max_records < 1:
            raise StrategyContractError("INVALID_MAX_RECORDS", repr(self.max_records))

    @property
    def telemetry_mode(self) -> str:
        return MODE_PASSIVE_SHADOW if self.enabled else MODE_DISABLED


@dataclass(frozen=True, slots=True)
class V3ShadowTelemetryRecord:
    """Immutable, secret-free side-by-side V2-vs-V3 passive shadow telemetry record."""

    cycle_ms: int
    symbol: str
    observed_1d_bars: int
    observed_4h_bars: int
    v3_warmup_ok: bool
    v2_direction: str
    v2_structure: str
    v2_volatility: str
    v2_liquidity: str
    v2_reason: str
    v2_eligible_strategy_ids: tuple[str, ...]
    v3_state: str
    v3_state_code: str
    v3_direction: str
    v3_direction_1d: str
    v3_direction_4h: str
    v3_structure_1d: str
    v3_structure_4h: str
    v3_vol_state_4h: str
    v3_er_1d: Decimal | None
    v3_er_4h: Decimal | None
    v3_vol_ratio_4h: Decimal | None
    v3_shock_active: bool
    v3_compression_active: bool
    v3_comp_release_bar: bool
    v3_eligible_strategy_ids: tuple[str, ...]
    v3_reason_codes: tuple[str, ...]
    liquidity_mode: str
    liquidity_status: str
    provisional_liquidity_heuristic_ok: bool | None
    observed_cost_scientific_qualification: bool
    direction_match: bool
    direction_diff: str
    state_diff: str
    admission_parity: bool
    v2_only_strategy_ids: tuple[str, ...]
    v3_only_strategy_ids: tuple[str, ...]
    divergence_codes: tuple[str, ...]
    record_sha256: str = ""
    schema_version: str = SCHEMA_VERSION
    telemetry_mode: str = MODE_PASSIVE_SHADOW
    authority_tag: str = NON_AUTHORITATIVE_TAG
    b2_exemption_tag: str = B2_EXEMPTION_TAG
    warmup_required_bars: int = WARMUP_V3
    provisional_liquidity_tag: str = PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL

    def __post_init__(self) -> None:
        if self.schema_version != SCHEMA_VERSION:
            raise StrategyContractError("INVALID_SCHEMA_VERSION", repr(self.schema_version))
        if self.telemetry_mode != MODE_PASSIVE_SHADOW:
            raise StrategyContractError("INVALID_TELEMETRY_MODE", repr(self.telemetry_mode))
        if self.authority_tag != NON_AUTHORITATIVE_TAG:
            raise StrategyContractError("INVALID_AUTHORITY_TAG", repr(self.authority_tag))
        if self.b2_exemption_tag != B2_EXEMPTION_TAG:
            raise StrategyContractError("INVALID_B2_EXEMPTION_TAG", repr(self.b2_exemption_tag))
        if self.warmup_required_bars != WARMUP_V3:
            raise StrategyContractError("INVALID_WARMUP_REQUIRED_BARS", repr(self.warmup_required_bars))
        if self.provisional_liquidity_tag != PROVISIONAL_LIQUIDITY_HEURISTIC_LABEL:
            raise StrategyContractError(
                "INVALID_PROVISIONAL_LIQUIDITY_TAG", repr(self.provisional_liquidity_tag)
            )
        _require_non_negative_int(self.cycle_ms, "cycle_ms")
        if type(self.symbol) is not str or not self.symbol:
            raise StrategyContractError("INVALID_SYMBOL", repr(self.symbol))
        _require_non_negative_int(self.observed_1d_bars, "observed_1d_bars")
        _require_non_negative_int(self.observed_4h_bars, "observed_4h_bars")
        for flag_name in (
            "v3_warmup_ok",
            "v3_shock_active",
            "v3_compression_active",
            "v3_comp_release_bar",
            "observed_cost_scientific_qualification",
            "direction_match",
            "admission_parity",
        ):
            _require_bool(getattr(self, flag_name), flag_name)
        if self.provisional_liquidity_heuristic_ok is not None:
            _require_bool(self.provisional_liquidity_heuristic_ok, "provisional_liquidity_heuristic_ok")
        for str_field in (
            "v2_direction",
            "v2_structure",
            "v2_volatility",
            "v2_liquidity",
            "v3_state",
            "v3_state_code",
            "v3_direction",
            "v3_direction_1d",
            "v3_direction_4h",
            "v3_structure_1d",
            "v3_structure_4h",
            "v3_vol_state_4h",
            "liquidity_mode",
            "liquidity_status",
            "direction_diff",
            "state_diff",
        ):
            val = getattr(self, str_field)
            if type(val) is not str or not val:
                raise StrategyContractError("INVALID_STRING_FIELD", str_field)
        if type(self.v2_reason) is not str:
            raise StrategyContractError("INVALID_STRING_FIELD", "v2_reason")
        for dec_field in ("v3_er_1d", "v3_er_4h", "v3_vol_ratio_4h"):
            _require_optional_finite_decimal(getattr(self, dec_field), dec_field)
        for tup_field in (
            "v2_eligible_strategy_ids",
            "v3_eligible_strategy_ids",
            "v3_reason_codes",
            "v2_only_strategy_ids",
            "v3_only_strategy_ids",
            "divergence_codes",
        ):
            _require_str_tuple(getattr(self, tup_field), tup_field)

        expected_dir_match = self.v2_direction == self.v3_direction
        if self.direction_match != expected_dir_match:
            raise StrategyContractError("INCONSISTENT_DIRECTION_MATCH")
        expected_dir_diff = "MATCH" if expected_dir_match else f"{self.v2_direction}->{self.v3_direction}"
        if self.direction_diff != expected_dir_diff:
            raise StrategyContractError("INCONSISTENT_DIRECTION_DIFF", repr(self.direction_diff))

        expected_digest = _compute_record_digest(self._payload_without_digest())
        if not self.record_sha256:
            object.__setattr__(self, "record_sha256", expected_digest)
        elif self.record_sha256 != expected_digest:
            raise StrategyContractError("RECORD_DIGEST_MISMATCH", repr(self.record_sha256))

    def _payload_without_digest(self) -> dict[str, Any]:
        return _normalize_for_json(
            {
                "schema_version": self.schema_version,
                "telemetry_mode": self.telemetry_mode,
                "authority_tag": self.authority_tag,
                "b2_exemption_tag": self.b2_exemption_tag,
                "cycle_ms": self.cycle_ms,
                "symbol": self.symbol,
                "warmup": {
                    "required_bars": self.warmup_required_bars,
                    "observed_1d_bars": self.observed_1d_bars,
                    "observed_4h_bars": self.observed_4h_bars,
                    "v3_warmup_ok": self.v3_warmup_ok,
                },
                "v2": {
                    "direction": self.v2_direction,
                    "structure": self.v2_structure,
                    "volatility": self.v2_volatility,
                    "liquidity": self.v2_liquidity,
                    "reason": self.v2_reason,
                    "eligible_strategy_ids": list(self.v2_eligible_strategy_ids),
                },
                "v3": {
                    "state": self.v3_state,
                    "state_code": self.v3_state_code,
                    "direction": self.v3_direction,
                    "direction_1d": self.v3_direction_1d,
                    "direction_4h": self.v3_direction_4h,
                    "structure_1d": self.v3_structure_1d,
                    "structure_4h": self.v3_structure_4h,
                    "vol_state_4h": self.v3_vol_state_4h,
                    "er_1d": self.v3_er_1d,
                    "er_4h": self.v3_er_4h,
                    "vol_ratio_4h": self.v3_vol_ratio_4h,
                    "shock_active": self.v3_shock_active,
                    "compression_active": self.v3_compression_active,
                    "comp_release_bar": self.v3_comp_release_bar,
                    "eligible_strategy_ids": list(self.v3_eligible_strategy_ids),
                    "reason_codes": list(self.v3_reason_codes),
                },
                "liquidity_telemetry": {
                    "liquidity_mode": self.liquidity_mode,
                    "liquidity_status": self.liquidity_status,
                    "provisional_liquidity_heuristic_ok": self.provisional_liquidity_heuristic_ok,
                    "provisional_liquidity_tag": self.provisional_liquidity_tag,
                    "observed_cost_scientific_qualification": self.observed_cost_scientific_qualification,
                },
                "diff": {
                    "direction_match": self.direction_match,
                    "direction_diff": self.direction_diff,
                    "state_diff": self.state_diff,
                    "admission_parity": self.admission_parity,
                    "v2_only_strategy_ids": list(self.v2_only_strategy_ids),
                    "v3_only_strategy_ids": list(self.v3_only_strategy_ids),
                    "divergence_codes": list(self.divergence_codes),
                },
            }
        )

    def to_canonical_dict(self) -> dict[str, Any]:
        """Return a fresh float-free, secret-free JSON-serializable dictionary."""
        payload = self._payload_without_digest()
        payload["record_sha256"] = self.record_sha256
        return payload

    def to_canonical_json(self) -> str:
        """Return deterministic canonical JSON text (no floats, no NaN/Inf)."""
        return _canonical_json_dumps(self.to_canonical_dict())


def build_v3_shadow_telemetry_record(
    inputs: StrategyEvaluationInput,
    *,
    comparison: RouterComparisonV2V3 | None = None,
    router_v2: RegimeRouterV2 | None = None,
    router_v3: RegimeRouterV3 | None = None,
    liquidity_mode: LiquidityModeV3 = LiquidityModeV3.LIVE_L2_STRICT,
    ref_notional_usdt: Decimal = DEFAULT_REF_NOTIONAL_USDT,
) -> V3ShadowTelemetryRecord:
    """Build one immutable, deterministic V2-vs-V3 shadow telemetry record.

    Wraps ``compare_v2_v3(...)`` without mutating ``inputs`` or altering V2
    routing decisions.
    """
    if not isinstance(inputs, StrategyEvaluationInput):
        raise StrategyContractError("INVALID_EVALUATION_INPUT", type(inputs).__name__)

    if comparison is None:
        comp = compare_v2_v3(
            inputs,
            router_v2=router_v2,
            router_v3=router_v3,
            liquidity_mode=liquidity_mode,
            ref_notional_usdt=ref_notional_usdt,
        )
    else:
        if not isinstance(comparison, RouterComparisonV2V3):
            raise StrategyContractError("INVALID_ROUTER_COMPARISON", type(comparison).__name__)
        if comparison.cycle_ms != inputs.cycle_ms or comparison.symbol != inputs.symbol:
            raise StrategyContractError(
                "COMPARISON_INPUT_MISMATCH",
                f"comp=({comparison.cycle_ms},{comparison.symbol}) inputs=({inputs.cycle_ms},{inputs.symbol})",
            )
        comp = comparison

    v2_state = comp.v2_route.state
    v3_snap = comp.v3_snapshot
    v2_dir = v2_state.direction.value
    v3_dir = v3_snap.direction.value
    dir_match = v2_dir == v3_dir
    dir_diff = "MATCH" if dir_match else f"{v2_dir}->{v3_dir}"
    state_diff = (
        f"{v2_state.structure.value}/{v2_state.volatility.value}"
        f"->{v3_snap.state_code}:{v3_snap.state.value}"
    )

    observed_1d = len(inputs.bars.get("1d", ()))
    observed_4h = len(inputs.bars.get("4h", ()))

    return V3ShadowTelemetryRecord(
        cycle_ms=comp.cycle_ms,
        symbol=comp.symbol,
        observed_1d_bars=observed_1d,
        observed_4h_bars=observed_4h,
        v3_warmup_ok=v3_snap.warmup_ok,
        v2_direction=v2_dir,
        v2_structure=v2_state.structure.value,
        v2_volatility=v2_state.volatility.value,
        v2_liquidity=v2_state.liquidity.value,
        v2_reason=comp.v2_route.reason,
        v2_eligible_strategy_ids=comp.v2_eligible_strategy_ids,
        v3_state=v3_snap.state.value,
        v3_state_code=v3_snap.state_code,
        v3_direction=v3_dir,
        v3_direction_1d=v3_snap.direction_1d.value,
        v3_direction_4h=v3_snap.direction_4h.value,
        v3_structure_1d=v3_snap.structure_1d.value,
        v3_structure_4h=v3_snap.structure_4h.value,
        v3_vol_state_4h=v3_snap.vol_state_4h.value,
        v3_er_1d=v3_snap.er_1d,
        v3_er_4h=v3_snap.er_4h,
        v3_vol_ratio_4h=v3_snap.vol_ratio_4h,
        v3_shock_active=v3_snap.shock_active,
        v3_compression_active=v3_snap.compression_active,
        v3_comp_release_bar=v3_snap.comp_release_bar,
        v3_eligible_strategy_ids=comp.v3_eligible_strategy_ids,
        v3_reason_codes=v3_snap.reason_codes,
        liquidity_mode=v3_snap.liquidity_mode.value,
        liquidity_status=v3_snap.liquidity_status,
        provisional_liquidity_heuristic_ok=v3_snap.liquidity_heuristic_ok,
        observed_cost_scientific_qualification=v3_snap.observed_cost_scientific_qualification,
        direction_match=dir_match,
        direction_diff=dir_diff,
        state_diff=state_diff,
        admission_parity=comp.admission_parity,
        v2_only_strategy_ids=comp.v2_only_strategy_ids,
        v3_only_strategy_ids=comp.v3_only_strategy_ids,
        divergence_codes=comp.divergence_codes,
    )


class RegimeV3ShadowTelemetryRecorder:
    """Bounded, opt-in, strictly ``DEFAULT_OFF`` passive shadow telemetry recorder.

    Never alters V2 routing, strategy eligibility, or Frozen B2. Performs zero
    filesystem, network, or wall-clock I/O.
    """

    def __init__(
        self,
        config: ShadowTelemetryConfig | None = None,
        *,
        router_v2: RegimeRouterV2 | None = None,
        router_v3: RegimeRouterV3 | None = None,
    ) -> None:
        cfg = ShadowTelemetryConfig() if config is None else config
        if not isinstance(cfg, ShadowTelemetryConfig):
            raise StrategyContractError("INVALID_TELEMETRY_CONFIG", type(cfg).__name__)
        if router_v2 is not None and not isinstance(router_v2, RegimeRouterV2):
            raise StrategyContractError("INVALID_ROUTER_V2", type(router_v2).__name__)
        if router_v3 is not None and not isinstance(router_v3, RegimeRouterV3):
            raise StrategyContractError("INVALID_ROUTER_V3", type(router_v3).__name__)

        self._config = cfg
        self._router_v2 = router_v2 or RegimeRouterV2()
        self._router_v3 = router_v3 or RegimeRouterV3(
            liquidity_mode=cfg.liquidity_mode,
            ref_notional_usdt=cfg.ref_notional_usdt,
        )
        self._records: list[V3ShadowTelemetryRecord] = []
        self._total_recorded: int = 0
        self._dropped_records: int = 0

    @property
    def config(self) -> ShadowTelemetryConfig:
        return self._config

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    @property
    def records(self) -> tuple[V3ShadowTelemetryRecord, ...]:
        return tuple(self._records)

    @property
    def total_recorded(self) -> int:
        return self._total_recorded

    @property
    def dropped_records(self) -> int:
        return self._dropped_records

    def record_cycle(
        self,
        inputs: StrategyEvaluationInput,
        *,
        v2_route: RegimeRouteV2 | None = None,
    ) -> V3ShadowTelemetryRecord | None:
        """Passively record one V2-vs-V3 parity snapshot when opted in.

        Returns ``None`` immediately with zero V3 execution when ``DEFAULT_OFF``.
        """
        if not self._config.enabled:
            return None
        if not isinstance(inputs, StrategyEvaluationInput):
            raise StrategyContractError("INVALID_EVALUATION_INPUT", type(inputs).__name__)
        if v2_route is not None and not isinstance(v2_route, RegimeRouteV2):
            raise StrategyContractError("INVALID_V2_ROUTE", type(v2_route).__name__)

        comparison = compare_v2_v3(
            inputs,
            router_v2=self._router_v2,
            router_v3=self._router_v3,
            liquidity_mode=self._config.liquidity_mode,
            ref_notional_usdt=self._config.ref_notional_usdt,
        )
        if v2_route is not None and comparison.v2_route != v2_route:
            raise StrategyContractError("V2_PASSTHROUGH_DRIFT_DETECTED")

        record = build_v3_shadow_telemetry_record(inputs, comparison=comparison)
        if len(self._records) >= self._config.max_records:
            self._records.pop(0)
            self._dropped_records += 1
        self._records.append(record)
        self._total_recorded += 1
        return record

    def observe_with_v2_passthrough(
        self,
        inputs: StrategyEvaluationInput,
    ) -> tuple[RegimeRouteV2, V3ShadowTelemetryRecord | None]:
        """Compute unmodified V2 route and optionally attach passive V3 shadow record.

        Guarantees that the returned ``RegimeRouteV2`` is bit-for-bit identical
        whether shadow telemetry is ``DEFAULT_OFF`` or opted in.
        """
        v2_route = self._router_v2.route(inputs)
        record = self.record_cycle(inputs, v2_route=v2_route)
        return v2_route, record

    def export_canonical_json_lines(self) -> tuple[str, ...]:
        """Return immutable tuple of canonical JSON lines for all buffered records."""
        return tuple(rec.to_canonical_json() for rec in self._records)

    def summary(self) -> Mapping[str, Any]:
        """Return an immutable, float-free aggregate telemetry summary."""
        state_counts: dict[str, int] = {state.value: 0 for state in RegimeStateV3}
        divergence_counts: dict[str, int] = {}
        symbols: set[str] = set()
        warmup_ok = 0
        insufficient_warmup = 0
        admission_parity = 0
        direction_match = 0
        provisional_flagged = 0

        for rec in self._records:
            symbols.add(rec.symbol)
            state_counts[rec.v3_state] = state_counts.get(rec.v3_state, 0) + 1
            if rec.v3_warmup_ok:
                warmup_ok += 1
            if rec.v3_state == RegimeStateV3.INSUFFICIENT_WARMUP.value:
                insufficient_warmup += 1
            if rec.admission_parity:
                admission_parity += 1
            if rec.direction_match:
                direction_match += 1
            if rec.provisional_liquidity_heuristic_ok is False:
                provisional_flagged += 1
            for code in rec.divergence_codes:
                divergence_counts[code] = divergence_counts.get(code, 0) + 1

        stored = len(self._records)
        return MappingProxyType(
            {
                "schema_version": SUMMARY_SCHEMA_VERSION,
                "enabled": self._config.enabled,
                "telemetry_mode": self._config.telemetry_mode,
                "authority_tag": NON_AUTHORITATIVE_TAG,
                "b2_exemption_tag": B2_EXEMPTION_TAG,
                "total_recorded": self._total_recorded,
                "stored_records": stored,
                "dropped_records": self._dropped_records,
                "warmup_ok_count": warmup_ok,
                "insufficient_warmup_count": insufficient_warmup,
                "admission_parity_count": admission_parity,
                "admission_divergence_count": stored - admission_parity,
                "direction_match_count": direction_match,
                "provisional_depth_flagged_count": provisional_flagged,
                "v3_state_counts": MappingProxyType(state_counts),
                "divergence_code_counts": MappingProxyType(dict(sorted(divergence_counts.items()))),
                "symbols": tuple(sorted(symbols)),
            }
        )
