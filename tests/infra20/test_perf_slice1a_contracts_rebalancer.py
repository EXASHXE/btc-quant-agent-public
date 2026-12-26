"""Regression tests for Slice 1A: canonical hashing/freezing fast paths & bounded daily_stats."""

from __future__ import annotations

import ast
import gc
import hashlib
import json
import sys
import tracemalloc
from collections import OrderedDict, UserDict, namedtuple
from collections.abc import Mapping
from decimal import Decimal
from enum import IntEnum, StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

import quant_core.strategy_contracts as sc
from quant_core.portfolio_v2 import (
    PORTFOLIO_STATE_SYMBOL,
    CandidateManifestV2,
    PortfolioTargetDecisionV2,
)
from quant_core.rebalancer import (
    _MAX_DAILY_STATS_DAYS,
    REBALANCER_CHECKPOINT_KIND,
    REBALANCER_CHECKPOINT_SCHEMA,
    PortfolioRebalancer,
    _DailyStats,
)
from quant_core.strategy_contracts import (
    DAY_MS,
    HOUR_MS,
    StrategyContractError,
    _normalize_for_json,
    canonical_encode,
    canonical_sha256,
    freeze_value,
)
from quant_core.strategy_v2 import StrategyStateV2

BASE_MS = 1_767_225_600_000  # 2026-01-01T00:00:00Z
ART_SHA = "c" * 64


def _reference_normalize(value: object) -> Any:
    """Reference implementation matching the original pre-Slice-1A _normalize_for_json."""
    if value is None or type(value) is bool or type(value) is int or type(value) is str:
        return value
    if isinstance(value, float):
        raise StrategyContractError("BINARY_FLOAT_FORBIDDEN", repr(value))
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise StrategyContractError("NON_FINITE_DECIMAL", repr(value))
        return format(value, "f")
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key in sorted(value.keys()):
            if type(key) is not str:
                raise StrategyContractError("NON_STRING_MAPPING_KEY", type(key).__name__)
            result[key] = _reference_normalize(value[key])
        return result
    if isinstance(value, (list, tuple)):
        return [_reference_normalize(item) for item in value]
    raise StrategyContractError("UNSUPPORTED_CANONICAL_TYPE", type(value).__name__)


def _reference_encode(value: object) -> str:
    return json.dumps(
        _reference_normalize(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _reference_sha256(value: object) -> str:
    return hashlib.sha256(_reference_encode(value).encode("utf-8")).hexdigest()


class _CustomMapping(Mapping[str, Any]):
    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def __iter__(self):
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)


class _DecimalSub(Decimal):
    pass


class _FloatSub(float):
    pass


class _ListSub(list):
    pass


class _TupleSub(tuple):
    pass


class _MyIntEnum(IntEnum):
    ONE = 1


class _MyStrEnum(StrEnum):
    A = "a"


_Pair = namedtuple("_Pair", ["x", "y"])


def test_slice1a_touched_core_modules_remain_pure_stdlib() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    targets = [
        repo_root / "packages/quant_core/src/quant_core/strategy_contracts.py",
        repo_root / "packages/quant_core/src/quant_core/rebalancer/models.py",
        repo_root / "packages/quant_core/src/quant_core/rebalancer/engine.py",
        repo_root / "packages/quant_core/src/quant_core/rebalancer/checkpoint.py",
        repo_root / "packages/quant_core/src/quant_core/rebalancer/__init__.py",
    ]
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    assert root in sys.stdlib_module_names, f"{path.name}: non-stdlib {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    continue
                root = (node.module or "").split(".")[0]
                assert root in sys.stdlib_module_names, f"{path.name}: non-stdlib {node.module}"


def test_canonical_encode_sha256_and_normalize_exact_parity_all_types_and_subclasses() -> None:
    # Includes flat primitive dicts (>=8 keys), long primitive lists/tuples (>=8 items),
    # bool vs int distinction, negative zero Decimal, scientific Decimals, Unicode/escaping,
    # and subclasses of Mapping, list, tuple, Decimal.
    samples: list[Any] = [
        None,
        True,
        False,
        0,
        1,
        -42,
        10**30,
        "",
        "plain",
        'quote"slash\\ctrl\x00\n\r\t\b\f',
        "café 日本語 🚀 \u2028\u2029",
        Decimal("0"),
        Decimal("-0.0"),
        Decimal("1E-8"),
        Decimal("1E+5"),
        Decimal("12345.678900"),
        _DecimalSub("3.1400"),
        [],
        (),
        [1, True, False, 0, None, "a", "b", "c", "d", "e"],
        tuple(f"v{i}" for i in range(20)),
        _ListSub([1, Decimal("2.5"), None]),
        _TupleSub(("x", False, 0)),
        _Pair(1, "two"),
        {},
        {f"k{i:02d}": i if i % 2 else f"val_{i}" for i in range(12)},
        {
            "bool_t": True,
            "bool_f": False,
            "int_1": 1,
            "int_0": 0,
            "none": None,
            "dec_neg0": Decimal("-0.0"),
            "dec_pos0": Decimal("0.0"),
            "dec_sub": _DecimalSub("0.00000001"),
            "ordered": OrderedDict([("z", 1), ("a", 2)]),
            "user": UserDict({"b": [True, 1, None], "a": "café"}),
            "custom_map": _CustomMapping({"m": _Pair(Decimal("1.5"), "ok")}),
            "ext_proxy": MappingProxyType({"nested": [1, 2, 3]}),
            "long_strs": [f"s{i}" for i in range(16)],
            "long_tup": tuple(range(16)),
        },
    ]

    for sample in samples:
        assert _normalize_for_json(sample) == _reference_normalize(sample)
        assert canonical_encode(sample) == _reference_encode(sample)
        assert canonical_sha256(sample) == _reference_sha256(sample)

        frozen = freeze_value(sample)
        assert _normalize_for_json(frozen) == _reference_normalize(sample)
        assert canonical_encode(frozen) == _reference_encode(sample)
        assert canonical_sha256(frozen) == _reference_sha256(sample)
        # Second call hits cached canonical_json / canonical_sha256.
        assert canonical_encode(frozen) == _reference_encode(sample)
        assert canonical_sha256(frozen) == _reference_sha256(sample)


def test_canonical_rejects_floats_nonfinite_decimals_and_unsupported_subclasses() -> None:
    for bad_float in (0.0, -0.0, 1.5, float("nan"), float("inf"), float("-inf"), _FloatSub(2.5)):
        for fn in (freeze_value, _normalize_for_json, canonical_encode, canonical_sha256):
            with pytest.raises(StrategyContractError, match="BINARY_FLOAT_FORBIDDEN"):
                fn({"x": bad_float})
            with pytest.raises(StrategyContractError, match="BINARY_FLOAT_FORBIDDEN"):
                fn([1, 2, 3, 4, 5, 6, 7, 8, bad_float])

    for bad_dec in (
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        _DecimalSub("NaN"),
    ):
        for fn in (freeze_value, _normalize_for_json, canonical_encode, canonical_sha256):
            with pytest.raises(StrategyContractError, match="NON_FINITE_DECIMAL"):
                fn({"d": bad_dec})

    for bad_obj in (_MyIntEnum.ONE, _MyStrEnum.A, b"bytes", {1, 2}, object()):
        for fn in (freeze_value, _normalize_for_json, canonical_encode, canonical_sha256):
            with pytest.raises(StrategyContractError, match="UNSUPPORTED_CANONICAL_TYPE"):
                fn({"bad": bad_obj})

    for bad_map in ({1: "a"}, {_MyStrEnum.A: "a"}, MappingProxyType({1: "a"})):
        for fn in (freeze_value, _normalize_for_json, canonical_encode, canonical_sha256):
            with pytest.raises(StrategyContractError, match="NON_STRING_MAPPING_KEY"):
                fn(bad_map)


def test_freeze_value_does_not_trust_external_mutable_mapping_proxy() -> None:
    backing: dict[str, Any] = {"a": [1, 2], "b": {"k": "v1"}}
    ext_proxy = MappingProxyType(backing)

    # External proxy MUST NOT be treated as already-frozen.
    frozen = freeze_value(ext_proxy)
    assert frozen is not ext_proxy
    assert isinstance(frozen, Mapping)
    assert frozen["a"] == (1, 2)
    assert isinstance(frozen["b"], Mapping)
    with pytest.raises(TypeError):
        frozen["c"] = "forbidden"  # type: ignore[index]
    with pytest.raises(TypeError):
        frozen["b"]["k"] = "forbidden"  # type: ignore[index]

    # Re-freezing an already freeze_value-created proxy IS an O(1) identity no-op.
    assert freeze_value(frozen) is frozen

    # Mutating the original backing dict updates ext_proxy, NEVER frozen!
    enc_ext_before = canonical_encode(ext_proxy)
    sha_ext_before = canonical_sha256(ext_proxy)
    enc_frozen_before = canonical_encode(frozen)
    sha_frozen_before = canonical_sha256(frozen)
    assert enc_ext_before == enc_frozen_before
    assert sha_ext_before == sha_frozen_before

    backing["a"].append(3)
    backing["b"]["k"] = "v2"
    backing["c"] = "added"

    # External proxy reflects mutations (never wrongly cached).
    assert canonical_encode(ext_proxy) == _reference_encode(backing)
    assert canonical_sha256(ext_proxy) == _reference_sha256(backing)
    assert canonical_sha256(ext_proxy) != sha_ext_before

    # Frozen proxy stays strictly immutable and unchanged.
    assert canonical_encode(frozen) == enc_frozen_before
    assert canonical_sha256(frozen) == sha_frozen_before

    # _normalize_for_json on frozen proxy returns a fresh mutable dict without corrupting frozen.
    norm = _normalize_for_json(frozen)
    norm["a"].append(999)
    norm["b"]["k"] = "mutated"
    assert canonical_encode(frozen) == enc_frozen_before


def test_wrapper_sha_cache_distinguishes_bool_int_decimal_and_literal_tuples() -> None:
    shared_payload = freeze_value({"sym": {"BTCUSDT": [f"p{i}" for i in range(16)]}})
    d_true = {"flag": True, "payload": dict(shared_payload)}
    d_one = {"flag": 1, "payload": dict(shared_payload)}
    d_false = {"flag": False, "payload": dict(shared_payload)}
    d_zero = {"flag": 0, "payload": dict(shared_payload)}
    d_neg0 = {"flag": Decimal("-0.0"), "payload": dict(shared_payload)}
    d_pos0 = {"flag": Decimal("0.0"), "payload": dict(shared_payload)}
    d_lit_m = {"flag": ("m", 1), "payload": dict(shared_payload)}

    variants = [d_true, d_one, d_false, d_zero, d_neg0, d_pos0, d_lit_m]
    shas = [canonical_sha256(v) for v in variants]
    assert len(set(shas)) == len(variants)
    for v, sha in zip(variants, shas, strict=True):
        assert sha == _reference_sha256(v)
        # Repeated call hits cache and matches reference.
        assert canonical_sha256(v) == _reference_sha256(v)


def test_strategy_state_v2_hashed_once_across_repeated_calls_and_gc_reclaims_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gc.collect()
    assert not hasattr(sc, "_FROZEN_PROXIES")

    payload = {
        "schema": "SP2_ENGINE_STATE_V4",
        "bar_count": 100,
        "sym": {
            s: {"close": [f"{100 + i * 0.1:.4f}" for i in range(120)]}
            for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT")
        },
        "last_close": {"BTCUSDT": "42000", "ETHUSDT": "2200", "SOLUSDT": "100"},
        "derisk_ratio_buf": {},
        "held_db": ["0.3", "0.2", "0.1"],
    }
    state = StrategyStateV2(
        strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
        strategy_version="1.0.0",
        spec_sha256=ART_SHA,
        symbol=PORTFOLIO_STATE_SYMBOL,
        state_version=1,
        updated_ms=BASE_MS,
        payload=payload,
    )

    ref_sha = _reference_sha256(state.to_canonical_dict())
    ref_json = _reference_encode({**state.to_canonical_dict(), "state_sha256": ref_sha})

    encode_calls = 0
    sha_calls = 0
    real_encode = sc.canonical_encode
    real_sha256 = hashlib.sha256

    def _counting_encode(value: object) -> str:
        nonlocal encode_calls
        encode_calls += 1
        return real_encode(value)

    def _counting_sha256(*args: Any, **kwargs: Any) -> Any:
        nonlocal sha_calls
        sha_calls += 1
        return real_sha256(*args, **kwargs)

    monkeypatch.setattr(sc, "canonical_encode", _counting_encode)
    monkeypatch.setattr(sc.hashlib, "sha256", _counting_sha256)

    # First state_sha256 call computes once; calls #2..#6 must be pure cache hits (0 encodes, 0 sha256).
    first_sha = state.state_sha256
    assert first_sha == ref_sha
    assert sha_calls == 1
    encodes_after_first = encode_calls
    assert encodes_after_first >= 1

    for _ in range(5):
        assert state.state_sha256 == ref_sha
    assert sha_calls == 1, f"expected 1 sha256 across 6 state_sha256 calls, got {sha_calls}"
    assert encode_calls == encodes_after_first, (
        f"expected 0 extra canonical_encode calls on cache hits, got {encode_calls - encodes_after_first}"
    )

    # to_json() and canonical_encode(state.payload) match bit-exact reference without re-hashing.
    assert state.to_json() == ref_json
    assert canonical_encode(state.payload) == _reference_encode(payload)
    assert sha_calls == 1

    # Drop state and verify GC reclaims frozen mappings cleanly (zero global registry).
    del state
    gc.collect()

    # Stress 500 state lifecycles under tracemalloc: proxy table stays flat and memory bounded.
    monkeypatch.setattr(sc, "canonical_encode", real_encode)
    monkeypatch.setattr(sc.hashlib, "sha256", real_sha256)
    gc.collect()
    tracemalloc.start()
    try:
        for i in range(1, 501):
            st = StrategyStateV2(
                strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
                strategy_version="1.0.0",
                spec_sha256=ART_SHA,
                symbol=PORTFOLIO_STATE_SYMBOL,
                state_version=i,
                updated_ms=BASE_MS + i * HOUR_MS,
                payload={
                    "bar_count": i,
                    "sym": {"BTCUSDT": {"close": [f"{i}.{j}" for j in range(32)]}},
                },
            )
            _ = st.state_sha256
            _ = st.state_sha256
            _ = st.to_json()
            if i == 100:
                del st
                gc.collect()
                snap_100 = tracemalloc.take_snapshot()
        del st
        gc.collect()
        snap_500 = tracemalloc.take_snapshot()
    finally:
        tracemalloc.stop()

    # Net tracemalloc growth over 400 discarded states must remain tiny (< 64 KB).
    net_delta_bytes = sum(s.size_diff for s in snap_500.compare_to(snap_100, "filename"))
    assert net_delta_bytes < 64 * 1024, f"unexpected cache memory growth: {net_delta_bytes} bytes"


def test_empty_and_small_flat_dicts_skip_proxy_registry_and_external_mutation_is_sound() -> None:
    gc.collect()

    # Empty dicts reuse singleton frozen mapping.
    e1 = freeze_value({})
    e2 = freeze_value(MappingProxyType({}))
    assert e1 is e2 is sc._EMPTY_FROZEN_MAPPING

    # Thousands of small flat dicts (like HourlyFeatureBarV2.source) freeze without any global registry.
    small_proxies = [freeze_value({"finality": "COMPLETE", "venue": f"v{i}"}) for i in range(1000)]
    assert small_proxies[0]["finality"] == "COMPLETE"
    del small_proxies

    # External mutable small MappingProxyType inside a wrapper dict with a registered proxy:
    # mutating the external backing dict MUST produce the updated SHA-256 (never a stale cache hit).
    reg_payload = freeze_value({"sym": {"BTCUSDT": [f"x{i}" for i in range(16)]}})
    ext_backing = {"k": "v1"}
    ext_mp = MappingProxyType(ext_backing)
    wrapper = {"payload": dict(reg_payload), "meta": ext_mp}
    sha1 = canonical_sha256(wrapper)
    assert sha1 == _reference_sha256(wrapper)

    ext_backing["k"] = "v2"
    sha2 = canonical_sha256(wrapper)
    assert sha2 == _reference_sha256(wrapper)
    assert sha2 != sha1


def test_retired_frozen_mapping_never_aliases_new_external_mapping_proxy() -> None:
    """Astra Stage 4A Finding 1 regression: CPython address reuse cannot confuse MappingProxyType."""
    for _ in range(512):
        old = freeze_value({"before": [1]})
        view = old.items()
        prior_enc = canonical_encode(old)
        assert prior_enc == '{"before":[1]}'
        del old

        raw: dict[str, Any] = {"after": [2]}
        mp = MappingProxyType(raw)
        assert len(view) == 1
        assert canonical_encode(mp) == canonical_encode(raw) == '{"after":[2]}'

        st_mp = StrategyStateV2(
            strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
            strategy_version="1.0.0",
            spec_sha256=ART_SHA,
            symbol=PORTFOLIO_STATE_SYMBOL,
            state_version=1,
            updated_ms=BASE_MS,
            payload={"nested": mp},
        )
        st_raw = StrategyStateV2(
            strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
            strategy_version="1.0.0",
            spec_sha256=ART_SHA,
            symbol=PORTFOLIO_STATE_SYMBOL,
            state_version=1,
            updated_ms=BASE_MS,
            payload={"nested": raw},
        )
        assert st_mp.state_sha256 == st_raw.state_sha256
        sha_before = st_mp.state_sha256
        raw["after"].append(3)
        assert list(st_mp.payload["nested"]["after"]) == [2]
        assert st_mp.state_sha256 == sha_before


def test_frozen_mapping_cross_process_pickle_reversed_and_private_immutability() -> None:
    """Astra Stage 4A R2 findings F1/F4 regression: fresh pickle tokens, reversed(), read-only backing."""
    import pickle
    import subprocess

    # R2-F4: reversed() matches MappingProxyType key order.
    fm = freeze_value({"a": (1, 2), "z": Decimal("2.00")})
    assert list(reversed(fm)) == ["z", "a"]

    # Private backing and attributes are strictly immutable.
    with pytest.raises(TypeError):
        fm._d["a"] = (9,)  # type: ignore[index]
    with pytest.raises(AttributeError):
        fm._d = {}  # type: ignore[misc]
    with pytest.raises(AttributeError):
        fm._token = 0  # type: ignore[misc]

    # R2-F1: Two fresh worker interpreters pickling frozen mappings must receive distinct parent tokens.
    src_root = str(Path(__file__).resolve().parents[2] / "packages/quant_core/src")
    parts = []
    for k in (1, 2):
        raw_bytes = subprocess.check_output(
            [
                sys.executable,
                "-B",
                "-c",
                (
                    f"import pickle, sys; sys.path.insert(0, {src_root!r}); "
                    "from quant_core.strategy_contracts import freeze_value; "
                    f"sys.stdout.buffer.write(pickle.dumps(freeze_value({{'v': {k}}})))"
                ),
            ]
        )
        parts.append(pickle.loads(raw_bytes))

    x, y = parts
    assert x._token != y._token
    anchor = freeze_value({"anchor": 1})
    s1 = StrategyStateV2(
        strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
        strategy_version="1.0.0",
        spec_sha256=ART_SHA,
        symbol=PORTFOLIO_STATE_SYMBOL,
        state_version=1,
        updated_ms=BASE_MS,
        payload={"a": anchor, "b": x},
    )
    s2 = StrategyStateV2(
        strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
        strategy_version="1.0.0",
        spec_sha256=ART_SHA,
        symbol=PORTFOLIO_STATE_SYMBOL,
        state_version=1,
        updated_ms=BASE_MS,
        payload={"a": anchor, "b": y},
    )
    assert s1.state_sha256 != s2.state_sha256
    assert s1.state_sha256 == _reference_sha256(s1.to_canonical_dict())
    assert s2.state_sha256 == _reference_sha256(s2.to_canonical_dict())
    assert StrategyStateV2.from_json(s1.to_json()).state_sha256 == s1.state_sha256
    assert StrategyStateV2.from_json(s2.to_json()).state_sha256 == s2.state_sha256


class _DummyPortfolioPlugin:
    def __init__(self, manifest: CandidateManifestV2) -> None:
        self._manifest = manifest

    @property
    def manifest_v2(self) -> CandidateManifestV2:
        return self._manifest

    def initial_state(self, cycle_ms: int) -> StrategyStateV2:
        return StrategyStateV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            symbol=PORTFOLIO_STATE_SYMBOL,
            state_version=1,
            updated_ms=cycle_ms,
            payload={"bars": 0},
        )

    def evaluate_portfolio_v2(
        self, frame, *, state=None, positions=None, equity_usdt=None, filter_specs=None
    ):
        raise NotImplementedError


def _make_rebalancer(*, max_daily_stats_days: int = _MAX_DAILY_STATS_DAYS) -> PortfolioRebalancer:
    manifest = CandidateManifestV2.build(
        strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
        strategy_version="1.0.0",
        plugin_module="quant_core.plugins.sp2_portfolio_plugin",
        symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT"),
        warmup_bars={"1h": 1440},
        parameters={"tag": "slice1a"},
        artifact_sha256=ART_SHA,
    )
    plugin = _DummyPortfolioPlugin(manifest)
    return PortfolioRebalancer(
        plugin,
        initial_cash=Decimal("1000"),
        start_ms=BASE_MS,
        max_daily_stats_days=max_daily_stats_days,
    )


def test_rebalancer_bounded_daily_stats_and_checkpoint_size_stay_flat() -> None:
    max_days = 7
    reb = _make_rebalancer(max_daily_stats_days=max_days)
    marks = {
        "BTCUSDT": Decimal("50000"),
        "ETHUSDT": Decimal("3000"),
        "SOLUSDT": Decimal("150"),
    }

    ckpt_sizes: list[int] = []
    # Simulate 30 distinct UTC days (2 cycles/day = 60 cycles) with flat target weights.
    state = reb.plugin.initial_state(BASE_MS)
    for day_idx in range(30):
        for hr in (0, 12):
            ts_ms = BASE_MS + day_idx * DAY_MS + hr * HOUR_MS
            state = state.with_payload({"bars": day_idx * 2 + hr}, updated_ms=ts_ms)
            decision = PortfolioTargetDecisionV2(
                strategy_id=reb.manifest.strategy_id,
                strategy_version=reb.manifest.strategy_version,
                spec_sha256=reb.manifest.spec_sha256,
                decision_ms=ts_ms,
                target_weights={"BTCUSDT": Decimal("0"), "ETHUSDT": Decimal("0"), "SOLUSDT": Decimal("0")},
                next_state=state,
            )
            res = reb.rebalance_decision(decision, marks=marks, _commit_state=state)
            assert res.state_sha256 == state.state_sha256
            assert res.decision_sha256 == decision.decision_sha256
        assert len(reb.daily_stats) <= max_days
        ckpt_sizes.append(len(canonical_encode(reb.checkpoint())))

    # Retained days are strictly the latest `max_days` UTC days.
    start_day = BASE_MS // DAY_MS
    expected_days = list(range(start_day + 30 - max_days, start_day + 30))
    assert sorted(reb.daily_stats.keys()) == expected_days

    # Checkpoint byte size plateaus once the rolling window fills (day 7..30 within +-128 B).
    assert max(ckpt_sizes[max_days:]) - min(ckpt_sizes[max_days:]) < 128

    # Explicit pruning works and returns number of evicted days.
    evicted = reb.prune_daily_stats(max_days=3)
    assert evicted == max_days - 3
    assert sorted(reb.daily_stats.keys()) == expected_days[-3:]


def test_rebalancer_checkpoint_cross_version_wire_compatibility() -> None:
    """Verify 100% forward/backward wire compatibility with legacy checkpoints (a77e8cc/4aca0eb/d896894)."""
    reb = _make_rebalancer(max_daily_stats_days=7)
    marks = {
        "BTCUSDT": Decimal("50000"),
        "ETHUSDT": Decimal("3000"),
        "SOLUSDT": Decimal("150"),
    }
    state = reb.plugin.initial_state(BASE_MS)
    decision = PortfolioTargetDecisionV2(
        strategy_id=reb.manifest.strategy_id,
        strategy_version=reb.manifest.strategy_version,
        spec_sha256=reb.manifest.spec_sha256,
        decision_ms=BASE_MS + HOUR_MS,
        target_weights={"BTCUSDT": Decimal("0"), "ETHUSDT": Decimal("0"), "SOLUSDT": Decimal("0")},
        next_state=state,
    )
    reb.rebalance_decision(decision, marks=marks, _commit_state=state)
    ckpt = reb.checkpoint()

    # Exact canonical top-level schema keys preserved (no new/removed keys breaking older versions).
    expected_keys = {
        "kind",
        "schema_version",
        "strategy_id",
        "strategy_version",
        "spec_sha256",
        "artifact_sha256",
        "initial_cash_usdt",
        "manifest",
        "effective_execution_profile",
        "effective_execution_profile_sha256",
        "avg_entry_px",
        "pending_cancel_stop_ids",
        "state_json",
        "state_sha256",
        "last_decision_ms",
        "child_seq",
        "cycle_count",
        "active_stops",
        "latest_decision",
        "latest_marks",
        "suppressed_counts",
        "recent_suppressed",
        "daily_stats",
    }
    assert ckpt["kind"] == REBALANCER_CHECKPOINT_KIND
    assert ckpt["schema_version"] == REBALANCER_CHECKPOINT_SCHEMA
    assert set(ckpt.keys()) == expected_keys

    # Simulate a legacy checkpoint containing 20 historical UTC days (> max_daily_stats_days=7).
    legacy_ckpt = json.loads(canonical_encode(ckpt))
    base_day = BASE_MS // DAY_MS
    legacy_ckpt["daily_stats"] = {
        str(base_day - 19 + i): _DailyStats(
            utc_day=base_day - 19 + i,
            start_equity_usdt=Decimal("1000"),
            end_equity_usdt=Decimal("1000"),
            cycles={str((base_day - 19 + i) * DAY_MS): "a" * 64},
        ).to_dict()
        for i in range(20)
    }
    legacy_encoded = canonical_encode(legacy_ckpt)

    # Backward compat: restoring a legacy 20-day checkpoint preserves byte-exact roundtrip!
    restored = _make_rebalancer(max_daily_stats_days=7)
    restored.restore(legacy_ckpt)
    assert len(restored.daily_stats) == 20
    assert canonical_encode(restored.checkpoint()) == legacy_encoded

    # Next new-day cycle prunes cleanly down to max_daily_stats_days=7.
    next_ts = (base_day + 1) * DAY_MS + HOUR_MS
    next_state = state.with_payload({"bars": 2}, updated_ms=next_ts)
    next_decision = PortfolioTargetDecisionV2(
        strategy_id=restored.manifest.strategy_id,
        strategy_version=restored.manifest.strategy_version,
        spec_sha256=restored.manifest.spec_sha256,
        decision_ms=next_ts,
        target_weights={"BTCUSDT": Decimal("0"), "ETHUSDT": Decimal("0"), "SOLUSDT": Decimal("0")},
        next_state=next_state,
    )
    restored.rebalance_decision(next_decision, marks=marks, _commit_state=next_state)
    assert len(restored.daily_stats) == 7
    assert (base_day + 1) in restored.daily_stats
