"""Fail-closed provenance, controlled synthetic-fixture factory, and empirical authorization gate.

Implements P1-01 security invariants for ML-03B (SYNTHETIC_ONLY / FAIL_CLOSED):
- Removes all permissive synthetic defaults and caller-asserted boolean provenance.
- Separates synthetic-only provenance (minted exclusively by the controlled package synthetic
  fixture factory with process-ephemeral HMAC seals and content digests) from real-source
  empirical provenance.
- Empirical target/outcome construction requires an opaque VerifiedEmpiricalCapability minted
  only by a genuine trusted verifier after validating actual Owner Grant, atomic reservation in
  QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2 (exact state, triggers, uniqueness), locked protocol
  SHA-256, code commit pin, feature-store/registry manifest pins, and approved source inventory.
- Empirical verifier integration is permanently DISABLED in ML-03B (no global switch,
  environment variable, hidden default, or fake trust root can enable real outcome access).
"""

from __future__ import annotations

import hashlib
import hmac
import math
import re
import secrets
import sqlite3
import struct
import weakref
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal, Protocol

import numpy as np
import pandas as pd

from .execution import Bar5m, FundingEvent
from .features import OutcomeAccessBlockedError
from .gate2 import (
    CANONICAL_MANIFEST_DIGEST,
    ExpectedEventManifest,
    FoldSpec,
    build_validated_manifest,
)
from .protocol import (
    A4_CROSS_ASSET_4H_NON_BTC_GATED,
    A4_REGIME_1D_ASOF_FEATURES,
    BAR_4H_MS,
    BAR_5M_MS,
    CANONICAL_HOLDOUT_CUTOFF_MS,
    CORE_SYMBOLS,
    EXPECTED_FOLDS,
    FROZEN_SOURCE_PINS,
    INCLUDED_4H_FEATURES,
    PROTOCOL_ID,
    PURGE_MS,
)

# Hardcoded disabled empirical verifier integration in ML-03B.
# Never reads environment variables, config files, or mutable flags.
EMPIRICAL_VERIFIER_INTEGRATION_ENABLED: Final[bool] = False
REQUIRED_LEDGER_SCHEMA: Final[str] = "QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2"
REQUIRED_LEDGER_TRIAL_STATE: Final[str] = "ACCESS_GRANTED"
REQUIRED_OWNER_GRANT_SCOPE: Final[str] = "ML03C_BOUNDED_EMPIRICAL_PILOT"

REQUIRED_LEDGER_TRIGGER_NAMES: Final[frozenset[str]] = frozenset(
    {
        "access_audit_log_insert_guard",
        "access_audit_log_no_delete",
        "access_audit_log_no_update",
        "global_trial_runs_immutable_update",
        "global_trial_runs_insert_guard",
        "global_trial_runs_no_delete",
        "global_trial_runs_sync_trial",
        "global_trials_create_initial_run",
        "global_trials_immutable_update",
        "global_trials_insert_guard",
        "global_trials_no_delete",
        "selectable_slot_policy_no_delete",
        "selectable_slot_policy_no_insert",
        "selectable_slot_policy_no_update",
        "stage2a_receipts_no_DELETE",
        "stage2a_receipts_no_INSERT",
        "stage2a_receipts_no_UPDATE",
    }
)

_HEX_64_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_HEX_40_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}$")
_PLACEHOLDER_MARKERS: Final[frozenset[str]] = frozenset(
    {
        "fake",
        "dummy",
        "placeholder",
        "todo",
        "tbd",
        "none",
        "null",
        "example",
        "mock",
        "bypass",
        "override",
        "test",
        "temp",
        "unknown",
        "n/a",
    }
)

# Process-ephemeral private signing key & mint registries (never exported).
_PROCESS_HMAC_KEY: Final[bytes] = secrets.token_bytes(32)


class _PrivateMintSentinel:
    """Module-private opaque sentinel required to mint sealed provenance/capability objects."""

    __slots__ = ()


_MINT_SENTINEL: Final[_PrivateMintSentinel] = _PrivateMintSentinel()
_SYNTHETIC_PROVENANCE_SEALS: weakref.WeakKeyDictionary[object, bytes] = weakref.WeakKeyDictionary()
_SYNTHETIC_BUNDLE_SEALS: weakref.WeakKeyDictionary[object, bytes] = weakref.WeakKeyDictionary()
# Always empty in ML-03B because empirical verifier integration is permanently disabled.
_EMPIRICAL_CAPABILITY_SEALS: weakref.WeakKeyDictionary[object, bytes] = weakref.WeakKeyDictionary()


def _is_empirical_verifier_integration_enabled() -> bool:
    """Immutable fail-closed gate: empirical verifier integration is disabled in ML-03B."""
    return False


def _hmac_digest(domain: str, fields: Sequence[str]) -> bytes:
    mac = hmac.new(_PROCESS_HMAC_KEY, domain.encode("utf-8"), hashlib.sha256)
    for part in fields:
        encoded = part.encode("utf-8")
        mac.update(struct.pack("<I", len(encoded)))
        mac.update(encoded)
    return mac.digest()


def _is_nonempty_nonplaceholder_id(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if len(stripped) < 8 or stripped != value:
        return False
    low = stripped.casefold()
    if low in _PLACEHOLDER_MARKERS:
        return False
    for marker in ("placeholder", "fake", "dummy", "bypass", "todo", "tbd"):
        if marker in low:
            return False
    return True


def _is_sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX_64_RE.match(value))


def _is_git_commit_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX_40_RE.match(value))


@dataclass(frozen=True, slots=True)
class FoldWindowConfig:
    """Fold window bounds for synthetic or canonical end-to-end execution."""

    fold: str
    train_start_ms: int
    train_end_exclusive_ms: int
    val_start_ms: int
    val_end_exclusive_ms: int
    val_evaluable_end_exclusive_ms: int


def _hash_panel_df(df: pd.DataFrame) -> str:
    """Deterministic SHA-256 over schema, metadata strings, and all float/int cell values."""
    h = hashlib.sha256()
    cols = tuple(str(c) for c in df.columns)
    h.update(f"rows={len(df)};cols={','.join(cols)}".encode())
    for col in cols:
        series = df[col]
        h.update(b"\x1f")
        h.update(col.encode("utf-8"))
        if pd.api.types.is_numeric_dtype(series.dtype):
            arr = np.ascontiguousarray(series.to_numpy(dtype=np.float64))
            # Normalize NaN payloads for platform-independent hashing
            nan_mask = np.isnan(arr)
            if nan_mask.any():
                arr = arr.copy()
                arr[nan_mask] = np.nan
            h.update(b"N")
            h.update(arr.tobytes())
        else:
            h.update(b"S")
            for val in series.tolist():
                encoded = repr(val).encode("utf-8")
                h.update(struct.pack("<I", len(encoded)))
                h.update(encoded)
    return h.hexdigest()


def _hash_bars_5m(bars_5m_by_symbol: Mapping[str, Sequence[Bar5m]]) -> str:
    h = hashlib.sha256()
    for sym in sorted(bars_5m_by_symbol.keys()):
        sym_bytes = str(sym).encode("utf-8")
        bars = bars_5m_by_symbol[sym]
        h.update(struct.pack("<II", len(sym_bytes), len(bars)))
        h.update(sym_bytes)
        buf = bytearray(len(bars) * 48)
        offset = 0
        for b in bars:
            struct.pack_into(
                "<qqdddd",
                buf,
                offset,
                int(b.open_ms),
                int(b.close_ms),
                float(b.open),
                float(b.high),
                float(b.low),
                float(b.close),
            )
            offset += 48
        h.update(buf)
    return h.hexdigest()


def _hash_funding(funding_by_symbol: Mapping[str, Sequence[FundingEvent]]) -> str:
    h = hashlib.sha256()
    for sym in sorted(funding_by_symbol.keys()):
        sym_bytes = str(sym).encode("utf-8")
        events = funding_by_symbol[sym]
        h.update(struct.pack("<II", len(sym_bytes), len(events)))
        h.update(sym_bytes)
        for ev in events:
            ev_sym = str(ev.symbol).encode("utf-8")
            h.update(struct.pack("<I", len(ev_sym)))
            h.update(ev_sym)
            h.update(
                struct.pack(
                    "<qddd",
                    int(ev.funding_time_ms),
                    float(ev.funding_rate),
                    float(ev.mark_price),
                    float(ev.interval_hours),
                )
            )
    return h.hexdigest()


def _hash_fold_windows(fold_windows: Sequence[FoldWindowConfig]) -> str:
    h = hashlib.sha256()
    h.update(struct.pack("<I", len(fold_windows)))
    for fw in fold_windows:
        f_bytes = str(fw.fold).encode("utf-8")
        h.update(struct.pack("<I", len(f_bytes)))
        h.update(f_bytes)
        h.update(
            struct.pack(
                "<qqqqq",
                int(fw.train_start_ms),
                int(fw.train_end_exclusive_ms),
                int(fw.val_start_ms),
                int(fw.val_end_exclusive_ms),
                int(fw.val_evaluable_end_exclusive_ms),
            )
        )
    return h.hexdigest()


class SyntheticFixtureProvenance:
    """Sealed provenance minted ONLY by the controlled package synthetic-fixture factory.

    Cannot be instantiated directly by callers, subclassed, copied, or unpickled.
    """

    __slots__ = (
        "__weakref__",
        "_bars_5m_sha256",
        "_derived_from_fixture_id",
        "_factory_name",
        "_fixture_id",
        "_fold_windows_sha256",
        "_funding_sha256",
        "_manifest_digest",
        "_panel_sha256",
        "_provenance_kind",
        "_seed",
        "_signal_strength",
        "_train_init_bars",
        "_val_bars_per_fold",
    )
    _provenance_kind: Literal["CONTROLLED_SYNTHETIC_FIXTURE"]
    _fixture_id: str
    _factory_name: str
    _seed: int
    _signal_strength: float
    _train_init_bars: int
    _val_bars_per_fold: int
    _derived_from_fixture_id: str | None
    _panel_sha256: str
    _bars_5m_sha256: str
    _funding_sha256: str
    _fold_windows_sha256: str
    _manifest_digest: str

    def __init__(
        self,
        *,
        fixture_id: str,
        factory_name: str,
        seed: int,
        signal_strength: float,
        train_init_bars: int,
        val_bars_per_fold: int,
        derived_from_fixture_id: str | None,
        panel_sha256: str,
        bars_5m_sha256: str,
        funding_sha256: str,
        fold_windows_sha256: str,
        manifest_digest: str,
        _mint_sentinel: object = None,
    ) -> None:
        if _mint_sentinel is not _MINT_SENTINEL:
            raise OutcomeAccessBlockedError(
                "Direct construction of SyntheticFixtureProvenance is prohibited; "
                "use controlled factory create_synthetic_pilot_fixture()",
                error_code="FORGED_SYNTHETIC_PROVENANCE",
            )
        object.__setattr__(self, "_provenance_kind", "CONTROLLED_SYNTHETIC_FIXTURE")
        object.__setattr__(self, "_fixture_id", fixture_id)
        object.__setattr__(self, "_factory_name", factory_name)
        object.__setattr__(self, "_seed", seed)
        object.__setattr__(self, "_signal_strength", signal_strength)
        object.__setattr__(self, "_train_init_bars", train_init_bars)
        object.__setattr__(self, "_val_bars_per_fold", val_bars_per_fold)
        object.__setattr__(self, "_derived_from_fixture_id", derived_from_fixture_id)
        object.__setattr__(self, "_panel_sha256", panel_sha256)
        object.__setattr__(self, "_bars_5m_sha256", bars_5m_sha256)
        object.__setattr__(self, "_funding_sha256", funding_sha256)
        object.__setattr__(self, "_fold_windows_sha256", fold_windows_sha256)
        object.__setattr__(self, "_manifest_digest", manifest_digest)
        _SYNTHETIC_PROVENANCE_SEALS[self] = self._compute_seal()

    def _compute_seal(self) -> bytes:
        return _hmac_digest(
            "SYNTHETIC_FIXTURE_PROVENANCE_V1",
            (
                str(self._provenance_kind),
                str(self._fixture_id),
                str(self._factory_name),
                str(self._seed),
                repr(float(self._signal_strength)),
                str(self._train_init_bars),
                str(self._val_bars_per_fold),
                str(self._derived_from_fixture_id or ""),
                str(self._panel_sha256),
                str(self._bars_5m_sha256),
                str(self._funding_sha256),
                str(self._fold_windows_sha256),
                str(self._manifest_digest),
            ),
        )

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("SyntheticFixtureProvenance is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("SyntheticFixtureProvenance is immutable")

    def __copy__(self) -> SyntheticFixtureProvenance:
        raise OutcomeAccessBlockedError(
            "Copying SyntheticFixtureProvenance is prohibited",
            error_code="FORGED_SYNTHETIC_PROVENANCE",
        )

    def __deepcopy__(self, memo: dict[int, Any]) -> SyntheticFixtureProvenance:
        raise OutcomeAccessBlockedError(
            "Deep-copying SyntheticFixtureProvenance is prohibited",
            error_code="FORGED_SYNTHETIC_PROVENANCE",
        )

    def __reduce__(self) -> Any:
        raise OutcomeAccessBlockedError(
            "Pickling SyntheticFixtureProvenance is prohibited",
            error_code="FORGED_SYNTHETIC_PROVENANCE",
        )

    @property
    def provenance_kind(self) -> Literal["CONTROLLED_SYNTHETIC_FIXTURE"]:
        return self._provenance_kind

    @property
    def fixture_id(self) -> str:
        return self._fixture_id

    @property
    def factory_name(self) -> str:
        return self._factory_name

    @property
    def seed(self) -> int:
        return self._seed

    @property
    def signal_strength(self) -> float:
        return self._signal_strength

    @property
    def train_init_bars(self) -> int:
        return self._train_init_bars

    @property
    def val_bars_per_fold(self) -> int:
        return self._val_bars_per_fold

    @property
    def derived_from_fixture_id(self) -> str | None:
        return self._derived_from_fixture_id

    @property
    def panel_sha256(self) -> str:
        return self._panel_sha256

    @property
    def bars_5m_sha256(self) -> str:
        return self._bars_5m_sha256

    @property
    def funding_sha256(self) -> str:
        return self._funding_sha256

    @property
    def fold_windows_sha256(self) -> str:
        return self._fold_windows_sha256

    @property
    def manifest_digest(self) -> str:
        return self._manifest_digest


class SyntheticFixtureBundle:
    """Immutable, factory-minted synthetic test bundle with verified provenance & content seals.

    Cannot be directly constructed by callers, subclassed, copied, or unpickled.
    Cannot authorize real-source data.
    """

    __slots__ = (
        "__weakref__",
        "_bars_5m_by_symbol",
        "_fold_windows",
        "_funding_by_symbol",
        "_manifest",
        "_panel_df",
        "_provenance",
    )
    _provenance: SyntheticFixtureProvenance
    _panel_df: pd.DataFrame
    _bars_5m_by_symbol: Mapping[str, tuple[Bar5m, ...]]
    _funding_by_symbol: Mapping[str, tuple[FundingEvent, ...]]
    _fold_windows: tuple[FoldWindowConfig, ...]
    _manifest: ExpectedEventManifest

    def __init__(
        self,
        *,
        provenance: SyntheticFixtureProvenance,
        panel_df: pd.DataFrame,
        bars_5m_by_symbol: Mapping[str, Sequence[Bar5m]],
        funding_by_symbol: Mapping[str, Sequence[FundingEvent]],
        fold_windows: Sequence[FoldWindowConfig],
        manifest: ExpectedEventManifest,
        _mint_sentinel: object = None,
    ) -> None:
        if _mint_sentinel is not _MINT_SENTINEL:
            raise OutcomeAccessBlockedError(
                "Direct construction of SyntheticFixtureBundle is prohibited; "
                "use controlled factory create_synthetic_pilot_fixture()",
                error_code="FORGED_SYNTHETIC_FIXTURE_BUNDLE",
            )
        frozen_bars = MappingProxyType({str(k): tuple(v) for k, v in bars_5m_by_symbol.items()})
        frozen_funding = MappingProxyType({str(k): tuple(v) for k, v in funding_by_symbol.items()})
        frozen_windows = tuple(fold_windows)
        object.__setattr__(self, "_provenance", provenance)
        object.__setattr__(self, "_panel_df", panel_df.copy(deep=True))
        object.__setattr__(self, "_bars_5m_by_symbol", frozen_bars)
        object.__setattr__(self, "_funding_by_symbol", frozen_funding)
        object.__setattr__(self, "_fold_windows", frozen_windows)
        object.__setattr__(self, "_manifest", manifest)
        _SYNTHETIC_BUNDLE_SEALS[self] = self._compute_seal()

    def _compute_seal(self) -> bytes:
        return _hmac_digest(
            "SYNTHETIC_FIXTURE_BUNDLE_V1",
            (
                str(self._provenance.fixture_id),
                str(self._provenance.panel_sha256),
                str(self._provenance.bars_5m_sha256),
                str(self._provenance.funding_sha256),
                str(self._provenance.fold_windows_sha256),
                str(self._provenance.manifest_digest),
            ),
        )

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("SyntheticFixtureBundle is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("SyntheticFixtureBundle is immutable")

    def __copy__(self) -> SyntheticFixtureBundle:
        raise OutcomeAccessBlockedError(
            "Copying SyntheticFixtureBundle is prohibited",
            error_code="FORGED_SYNTHETIC_FIXTURE_BUNDLE",
        )

    def __deepcopy__(self, memo: dict[int, Any]) -> SyntheticFixtureBundle:
        raise OutcomeAccessBlockedError(
            "Deep-copying SyntheticFixtureBundle is prohibited",
            error_code="FORGED_SYNTHETIC_FIXTURE_BUNDLE",
        )

    def __reduce__(self) -> Any:
        raise OutcomeAccessBlockedError(
            "Pickling SyntheticFixtureBundle is prohibited",
            error_code="FORGED_SYNTHETIC_FIXTURE_BUNDLE",
        )

    @property
    def provenance(self) -> SyntheticFixtureProvenance:
        return self._provenance

    @property
    def panel_df(self) -> pd.DataFrame:
        return self._panel_df.copy(deep=True)

    @property
    def bars_5m_by_symbol(self) -> Mapping[str, tuple[Bar5m, ...]]:
        return self._bars_5m_by_symbol

    @property
    def funding_by_symbol(self) -> Mapping[str, tuple[FundingEvent, ...]]:
        return self._funding_by_symbol

    @property
    def fold_windows(self) -> tuple[FoldWindowConfig, ...]:
        return self._fold_windows

    @property
    def manifest(self) -> ExpectedEventManifest:
        return self._manifest


def verify_synthetic_fixture_bundle(bundle: Any) -> SyntheticFixtureProvenance:
    """Fail-closed verifier for SyntheticFixtureBundle authenticity and content integrity."""
    if isinstance(bundle, (EmpiricalSourceBundle, EmpiricalSourceProvenance)):
        raise OutcomeAccessBlockedError(
            "Real-source empirical object rejected in synthetic-only execution path",
            error_code="REAL_SOURCE_REJECTED_IN_SYNTHETIC_PATH",
        )
    if type(bundle) is not SyntheticFixtureBundle:
        raise OutcomeAccessBlockedError(
            "Synthetic execution requires an authentic SyntheticFixtureBundle minted by "
            "create_synthetic_pilot_fixture(); caller-supplied frames, booleans, or subclasses "
            "are prohibited",
            error_code="UNVERIFIED_SYNTHETIC_PROVENANCE",
        )

    expected_bundle_seal = _SYNTHETIC_BUNDLE_SEALS.get(bundle)
    if expected_bundle_seal is None:
        raise OutcomeAccessBlockedError(
            "Forged or unregistered SyntheticFixtureBundle rejected",
            error_code="FORGED_SYNTHETIC_FIXTURE_BUNDLE",
        )

    prov = bundle._provenance
    if type(prov) is not SyntheticFixtureProvenance:
        raise OutcomeAccessBlockedError(
            "Forged or invalid SyntheticFixtureProvenance attached to bundle",
            error_code="FORGED_SYNTHETIC_PROVENANCE",
        )

    expected_prov_seal = _SYNTHETIC_PROVENANCE_SEALS.get(prov)
    if expected_prov_seal is None or not hmac.compare_digest(
        expected_prov_seal, prov._compute_seal()
    ):
        raise OutcomeAccessBlockedError(
            "SyntheticFixtureProvenance seal verification failed (tampered or forged)",
            error_code="FORGED_SYNTHETIC_PROVENANCE",
        )

    if prov.provenance_kind != "CONTROLLED_SYNTHETIC_FIXTURE":
        raise OutcomeAccessBlockedError(
            "Synthetic provenance kind mismatch",
            error_code="FORGED_SYNTHETIC_PROVENANCE",
        )

    if not hmac.compare_digest(expected_bundle_seal, bundle._compute_seal()):
        raise OutcomeAccessBlockedError(
            "SyntheticFixtureBundle seal verification failed (tampered or forged)",
            error_code="SYNTHETIC_FIXTURE_TAMPERED",
        )

    # Re-verify manifest integrity & non-canonical status
    bundle._manifest.verify_integrity(require_canonical=False)
    if bundle._manifest.is_canonical:
        raise OutcomeAccessBlockedError(
            "Synthetic fixture bundle cannot carry a canonical empirical manifest",
            error_code="SYNTHETIC_CANONICAL_CONFLICT",
        )

    # Live content-digest verification catches any in-place mutation or object.__setattr__ swap
    if (
        _hash_panel_df(bundle._panel_df) != prov.panel_sha256
        or _hash_bars_5m(bundle._bars_5m_by_symbol) != prov.bars_5m_sha256
        or _hash_funding(bundle._funding_by_symbol) != prov.funding_sha256
        or _hash_fold_windows(bundle._fold_windows) != prov.fold_windows_sha256
        or bundle._manifest.manifest_digest != prov.manifest_digest
    ):
        raise OutcomeAccessBlockedError(
            "SyntheticFixtureBundle payload digest mismatch (in-place mutation or payload swap detected)",
            error_code="SYNTHETIC_FIXTURE_TAMPERED",
        )
    return prov


def create_synthetic_pilot_fixture(
    *,
    train_init_bars: int = 84,
    val_bars_per_fold: int = 36,
    signal_strength: float = 0.75,
    seed: int = 20261209,
    base_ms: int = 1_704_067_200_000,
) -> SyntheticFixtureBundle:
    """Controlled package synthetic-fixture factory.

    Generates a purely synthetic, fully causal 5-fold 4h + 1d + 5m + funding universe
    internally from RNG parameters (never accepts caller-provided DataFrames or bars) and
    seals it with a process-ephemeral HMAC provenance token and content digests.
    """
    if isinstance(train_init_bars, bool) or not isinstance(train_init_bars, int) or train_init_bars < 30:
        raise ValueError("train_init_bars must be an integer >= 30")
    if isinstance(val_bars_per_fold, bool) or not isinstance(val_bars_per_fold, int) or val_bars_per_fold < 6:
        raise ValueError("val_bars_per_fold must be an integer >= 6")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise TypeError("seed must be a non-bool integer")
    if isinstance(base_ms, bool) or not isinstance(base_ms, int) or (base_ms % BAR_4H_MS) != 0:
        raise ValueError("base_ms must be a 4h-aligned UTC epoch millisecond integer")
    if isinstance(signal_strength, bool) or not isinstance(signal_strength, (int, float)) or not math.isfinite(float(signal_strength)):
        raise ValueError("signal_strength must be a finite float")

    sig_strength = float(signal_strength)
    rng = np.random.default_rng(seed)
    evaluable_4h_bars = train_init_bars + 7 + 5 * val_bars_per_fold
    total_5m_4h_bars = evaluable_4h_bars + 8
    ts_4h_all = [base_ms + i * BAR_4H_MS for i in range(total_5m_4h_bars)]
    if ts_4h_all[-1] + BAR_4H_MS >= CANONICAL_HOLDOUT_CUTOFF_MS:
        raise ValueError("Synthetic fixture timeline must remain strictly below CANONICAL_HOLDOUT_CUTOFF_MS")
    ts_4h = ts_4h_all[:evaluable_4h_bars]

    rows: list[dict[str, object]] = []
    bars_5m: dict[str, list[Bar5m]] = {s: [] for s in CORE_SYMBOLS}
    funding_map: dict[str, list[FundingEvent]] = {s: [] for s in CORE_SYMBOLS}

    for s_idx, sym in enumerate(CORE_SYMBOLS):
        lat = rng.normal(0.0, 1.0, size=total_5m_4h_bars)
        vol = np.full(evaluable_4h_bars, 0.025 + 0.005 * s_idx)

        price = 100.0 * (1.0 + s_idx)
        for i, t_ms in enumerate(ts_4h_all):
            active_sig = float(np.mean([lat[j] for j in range(max(0, i - 5), i + 1)]))
            bar_4h_drift = sig_strength * 0.008 * active_sig + float(rng.normal(0.0, 0.0015))
            step_5m_drift = bar_4h_drift / 48.0

            for m in range(48):
                o_ms = t_ms + m * BAR_5M_MS
                c_ms = o_ms + BAR_5M_MS
                p_open = price
                p_close = p_open * math.exp(step_5m_drift + float(rng.normal(0.0, 0.0002)))
                p_high = max(p_open, p_close) * 1.0005
                p_low = min(p_open, p_close) * 0.9995
                bars_5m[sym].append(Bar5m(o_ms, c_ms, p_open, p_high, p_low, p_close))
                price = p_close

            if sym == "SOLUSDT" and i >= evaluable_4h_bars // 2:
                funding_map[sym].append(FundingEvent(sym, t_ms + 7_200_000, 0.00005, price, 2.0))
                funding_map[sym].append(FundingEvent(sym, t_ms + BAR_4H_MS, 0.00005, price, 2.0))
            elif (t_ms % (8 * 3_600_000)) == 0:
                funding_map[sym].append(FundingEvent(sym, t_ms, 0.0001, price, 8.0))

        for i, t_ms in enumerate(ts_4h):
            row: dict[str, object] = {
                "symbol": sym,
                "frame": "4h",
                "open_ms": t_ms - BAR_4H_MS,
                "close_ms": t_ms,
                "available_ms": t_ms,
                "decision_ms": t_ms,
            }
            for f_idx, col in enumerate(INCLUDED_4H_FEATURES):
                if col in A4_CROSS_ASSET_4H_NON_BTC_GATED and sym == "BTCUSDT":
                    row[col] = float("nan")
                elif col == "ema_slope_20_atr":
                    row[col] = float(lat[i] + rng.normal(0.0, 0.15))
                elif col == "taker_buy_imbalance":
                    row[col] = float(0.8 * lat[i] + rng.normal(0.0, 0.25))
                elif col == "realized_vol_24h_equiv":
                    row[col] = float(vol[i])
                elif col == "funding_event_carry_bps_day":
                    row[col] = float(1.5 + 0.5 * rng.normal())
                elif col == "crowding_overlay_score":
                    row[col] = float(-0.3 * lat[i] + rng.normal(0.0, 0.5))
                elif col == "oi_log_change_6":
                    row[col] = float(0.5 * lat[i] + rng.normal(0.0, 0.4))
                elif col == "taker_ls_vol_log_ratio":
                    row[col] = float("nan") if (i % 11 == 0) else float(rng.normal(0.0, 0.5))
                elif col == "global_ls_log_ratio":
                    row[col] = float("nan") if (i % 23 == 0) else float(rng.normal(0.0, 0.5))
                elif col == "log_return_1":
                    row[col] = float(lat[i] * 2.0 + rng.normal(0.0, 0.05))
                else:
                    row[col] = float(rng.normal(0.0, 1.0) + 0.05 * (f_idx % 3) * lat[i])

            for d_col in A4_REGIME_1D_ASOF_FEATURES:
                row[d_col] = float(0.4 * lat[i] + rng.normal(0.0, 0.5))
            rows.append(row)

    panel_df = pd.DataFrame(rows).sort_values(["decision_ms", "symbol"]).reset_index(drop=True)

    first_val_idx = train_init_bars + 7
    fold_windows: list[FoldWindowConfig] = []
    fold_specs: list[FoldSpec] = []
    for k, f in enumerate(EXPECTED_FOLDS):
        val_start_idx = first_val_idx + k * val_bars_per_fold
        val_end_idx = val_start_idx + val_bars_per_fold
        val_start = ts_4h_all[val_start_idx]
        val_end = ts_4h_all[val_end_idx]
        train_end_excl = val_start - PURGE_MS
        fold_windows.append(
            FoldWindowConfig(
                fold=f,
                train_start_ms=ts_4h[0],
                train_end_exclusive_ms=train_end_excl,
                val_start_ms=val_start,
                val_end_exclusive_ms=val_end,
                val_evaluable_end_exclusive_ms=val_end,
            )
        )
        fold_specs.append(
            FoldSpec(
                fold=f,
                val_start_ms=val_start,
                val_end_exclusive_ms=val_end,
                val_evaluable_end_exclusive_ms=val_end,
                expected_bars_per_symbol=val_bars_per_fold,
            )
        )

    manifest = build_validated_manifest(fold_specs, source="CONTROLLED_SYNTHETIC_FIXTURE_FACTORY")
    panel_sha = _hash_panel_df(panel_df)
    bars_sha = _hash_bars_5m(bars_5m)
    fund_sha = _hash_funding(funding_map)
    fw_sha = _hash_fold_windows(fold_windows)
    fixture_id = f"SYNTH-{seed}-{panel_sha[:12]}-{bars_sha[:12]}"

    prov = SyntheticFixtureProvenance(
        fixture_id=fixture_id,
        factory_name="create_synthetic_pilot_fixture",
        seed=seed,
        signal_strength=sig_strength,
        train_init_bars=train_init_bars,
        val_bars_per_fold=val_bars_per_fold,
        derived_from_fixture_id=None,
        panel_sha256=panel_sha,
        bars_5m_sha256=bars_sha,
        funding_sha256=fund_sha,
        fold_windows_sha256=fw_sha,
        manifest_digest=manifest.manifest_digest,
        _mint_sentinel=_MINT_SENTINEL,
    )
    return SyntheticFixtureBundle(
        provenance=prov,
        panel_df=panel_df,
        bars_5m_by_symbol=bars_5m,
        funding_by_symbol=funding_map,
        fold_windows=fold_windows,
        manifest=manifest,
        _mint_sentinel=_MINT_SENTINEL,
    )


def derive_perturbed_synthetic_fixture(
    fixture: SyntheticFixtureBundle,
    *,
    perturb_from_ms: int,
    open_mult: float = 3.0,
    high_mult: float = 3.5,
    low_mult: float = 2.5,
    close_mult: float = 2.8,
) -> SyntheticFixtureBundle:
    """Controlled derivation on an already-verified SyntheticFixtureBundle for causal leakage tests.

    Verifies the parent fixture's authenticity and integrity first; never accepts real-source
    data or caller-provided frames.
    """
    parent_prov = verify_synthetic_fixture_bundle(fixture)
    if isinstance(perturb_from_ms, bool) or not isinstance(perturb_from_ms, int):
        raise TypeError("perturb_from_ms must be an integer epoch ms")
    for mult_name, mult_val in (
        ("open_mult", open_mult),
        ("high_mult", high_mult),
        ("low_mult", low_mult),
        ("close_mult", close_mult),
    ):
        if isinstance(mult_val, bool) or not isinstance(mult_val, (int, float)) or not math.isfinite(float(mult_val)) or float(mult_val) <= 0.0:
            raise ValueError(f"{mult_name} must be a finite positive float")

    bars_perturbed: dict[str, list[Bar5m]] = {}
    for sym, blist in fixture._bars_5m_by_symbol.items():
        bars_perturbed[sym] = [
            Bar5m(
                b.open_ms,
                b.close_ms,
                b.open * float(open_mult),
                b.high * float(high_mult),
                b.low * float(low_mult),
                b.close * float(close_mult),
            )
            if b.open_ms >= perturb_from_ms
            else b
            for b in blist
        ]

    bars_sha = _hash_bars_5m(bars_perturbed)
    fixture_id = f"SYNTH-PERT-{parent_prov.seed}-{parent_prov.panel_sha256[:10]}-{bars_sha[:12]}"
    prov = SyntheticFixtureProvenance(
        fixture_id=fixture_id,
        factory_name="derive_perturbed_synthetic_fixture",
        seed=parent_prov.seed,
        signal_strength=parent_prov.signal_strength,
        train_init_bars=parent_prov.train_init_bars,
        val_bars_per_fold=parent_prov.val_bars_per_fold,
        derived_from_fixture_id=parent_prov.fixture_id,
        panel_sha256=parent_prov.panel_sha256,
        bars_5m_sha256=bars_sha,
        funding_sha256=parent_prov.funding_sha256,
        fold_windows_sha256=parent_prov.fold_windows_sha256,
        manifest_digest=parent_prov.manifest_digest,
        _mint_sentinel=_MINT_SENTINEL,
    )
    return SyntheticFixtureBundle(
        provenance=prov,
        panel_df=fixture._panel_df,
        bars_5m_by_symbol=bars_perturbed,
        funding_by_symbol=fixture._funding_by_symbol,
        fold_windows=fixture._fold_windows,
        manifest=fixture._manifest,
        _mint_sentinel=_MINT_SENTINEL,
    )


@dataclass(frozen=True, slots=True)
class EmpiricalSourceProvenance:
    """Typed provenance descriptor for real market / feature-store empirical inputs.

    Constructing this descriptor NEVER grants execution or target-construction authority.
    """

    feature_store_root: str
    feature_store_manifest_sha256: str
    feature_store_reproducible_content_hash: str
    feature_registry_manifest_sha256: str
    feature_registry_hash: str
    source_inventory_path: str
    source_inventory_sha256: str
    holdout_cutoff_ms: int = CANONICAL_HOLDOUT_CUTOFF_MS
    provenance_kind: Literal["REAL_MARKET_SOURCE"] = "REAL_MARKET_SOURCE"


@dataclass(frozen=True, slots=True)
class EmpiricalSourceBundle:
    """Typed container for real empirical source frames + provenance metadata.

    Rejected unconditionally by synthetic entrypoints, and rejected by empirical entrypoints
    unless accompanied by an opaque VerifiedEmpiricalCapability minted by a genuine trusted
    verifier (which is disabled in ML-03B).
    """

    provenance: EmpiricalSourceProvenance
    panel_df: pd.DataFrame
    bars_5m_by_symbol: Mapping[str, Sequence[Bar5m]]
    funding_by_symbol: Mapping[str, Sequence[FundingEvent]]
    fold_windows: Sequence[FoldWindowConfig]


class VerifiedEmpiricalCapability:
    """Opaque empirical authorization capability minted ONLY by a genuine trusted verifier.

    Direct instantiation, subclassing, copying, unpickling, or forging via object.__new__
    is prohibited and fails closed with OutcomeAccessBlockedError.
    In ML-03B (SYNTHETIC_ONLY / FAIL_CLOSED), no trusted verifier integration is active and
    no VerifiedEmpiricalCapability can be minted.
    """

    __slots__ = (
        "__weakref__",
        "_canonical_manifest_digest",
        "_code_commit_sha",
        "_feature_registry_hash",
        "_feature_registry_manifest_sha256",
        "_feature_store_manifest_sha256",
        "_feature_store_reproducible_content_hash",
        "_holdout_cutoff_ms",
        "_owner_grant_id",
        "_protocol_id",
        "_r1_1_prereg_json_sha256",
        "_run_id",
        "_source_inventory_sha256",
        "_trial_id",
    )
    _protocol_id: str
    _owner_grant_id: str
    _trial_id: str
    _run_id: str
    _code_commit_sha: str
    _r1_1_prereg_json_sha256: str
    _canonical_manifest_digest: str
    _feature_store_manifest_sha256: str
    _feature_store_reproducible_content_hash: str
    _feature_registry_manifest_sha256: str
    _feature_registry_hash: str
    _source_inventory_sha256: str
    _holdout_cutoff_ms: int

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        raise OutcomeAccessBlockedError(
            "Direct construction of VerifiedEmpiricalCapability is prohibited; "
            "capabilities may only be minted by a genuine trusted EmpiricalAuthorizationVerifier "
            "(disabled in ML-03B SYNTHETIC_ONLY / FAIL_CLOSED mode)",
            error_code="FORGED_EMPIRICAL_CAPABILITY",
        )

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("VerifiedEmpiricalCapability is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("VerifiedEmpiricalCapability is immutable")

    def __copy__(self) -> VerifiedEmpiricalCapability:
        raise OutcomeAccessBlockedError(
            "Copying VerifiedEmpiricalCapability is prohibited",
            error_code="FORGED_EMPIRICAL_CAPABILITY",
        )

    def __deepcopy__(self, memo: dict[int, Any]) -> VerifiedEmpiricalCapability:
        raise OutcomeAccessBlockedError(
            "Deep-copying VerifiedEmpiricalCapability is prohibited",
            error_code="FORGED_EMPIRICAL_CAPABILITY",
        )

    def __reduce__(self) -> Any:
        raise OutcomeAccessBlockedError(
            "Pickling VerifiedEmpiricalCapability is prohibited",
            error_code="FORGED_EMPIRICAL_CAPABILITY",
        )


def verify_empirical_capability(
    capability: Any,
    *,
    source: EmpiricalSourceBundle | None = None,
) -> VerifiedEmpiricalCapability:
    """Lowest-boundary fail-closed verifier for empirical target/outcome execution."""
    if isinstance(source, (SyntheticFixtureBundle, SyntheticFixtureProvenance)):
        raise OutcomeAccessBlockedError(
            "Synthetic fixture object cannot be executed through empirical entrypoint",
            error_code="SYNTHETIC_FIXTURE_NOT_EMPIRICAL",
        )
    if source is not None and type(source) is not EmpiricalSourceBundle:
        raise OutcomeAccessBlockedError(
            "Empirical execution requires an explicit EmpiricalSourceBundle",
            error_code="UNVERIFIED_EMPIRICAL_SOURCE",
        )
    if (
        not _is_empirical_verifier_integration_enabled()
        or not EMPIRICAL_VERIFIER_INTEGRATION_ENABLED
    ):
        raise OutcomeAccessBlockedError(
            "Empirical target/outcome execution is BLOCKED in ML-03B (SYNTHETIC_ONLY / FAIL_CLOSED): "
            "ML-03C empirical verifier integration is disabled pending separate Owner grant, "
            "atomic QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2 reservation, and genuine trusted verifier",
            error_code="EMPIRICAL_VERIFIER_INTEGRATION_DISABLED",
        )
    if type(capability) is not VerifiedEmpiricalCapability:
        raise OutcomeAccessBlockedError(
            "Empirical execution requires an opaque VerifiedEmpiricalCapability minted by a "
            "trusted verifier; strings, booleans, dicts, or public dataclasses are rejected",
            error_code="INVALID_EMPIRICAL_CAPABILITY",
        )
    expected_seal = _EMPIRICAL_CAPABILITY_SEALS.get(capability)
    if expected_seal is None:
        raise OutcomeAccessBlockedError(
            "Forged or unregistered VerifiedEmpiricalCapability rejected",
            error_code="FORGED_EMPIRICAL_CAPABILITY",
        )
    actual_seal = _hmac_digest(
        "VERIFIED_EMPIRICAL_CAPABILITY_V1",
        (
            str(getattr(capability, "_protocol_id", "")),
            str(getattr(capability, "_owner_grant_id", "")),
            str(getattr(capability, "_trial_id", "")),
            str(getattr(capability, "_run_id", "")),
            str(getattr(capability, "_code_commit_sha", "")),
            str(getattr(capability, "_r1_1_prereg_json_sha256", "")),
            str(getattr(capability, "_canonical_manifest_digest", "")),
            str(getattr(capability, "_feature_store_manifest_sha256", "")),
            str(getattr(capability, "_feature_store_reproducible_content_hash", "")),
            str(getattr(capability, "_feature_registry_manifest_sha256", "")),
            str(getattr(capability, "_feature_registry_hash", "")),
            str(getattr(capability, "_source_inventory_sha256", "")),
            str(getattr(capability, "_holdout_cutoff_ms", "")),
        ),
    )
    if not hmac.compare_digest(expected_seal, actual_seal):
        raise OutcomeAccessBlockedError(
            "VerifiedEmpiricalCapability HMAC verification failed",
            error_code="FORGED_EMPIRICAL_CAPABILITY",
        )
    if source is not None:
        prov = source.provenance
        if (
            prov.provenance_kind != "REAL_MARKET_SOURCE"
            or prov.feature_store_manifest_sha256 != capability._feature_store_manifest_sha256
            or prov.feature_store_reproducible_content_hash
            != capability._feature_store_reproducible_content_hash
            or prov.feature_registry_manifest_sha256 != capability._feature_registry_manifest_sha256
            or prov.feature_registry_hash != capability._feature_registry_hash
            or prov.source_inventory_sha256 != capability._source_inventory_sha256
            or prov.holdout_cutoff_ms != CANONICAL_HOLDOUT_CUTOFF_MS
            or capability._holdout_cutoff_ms != CANONICAL_HOLDOUT_CUTOFF_MS
        ):
            raise OutcomeAccessBlockedError(
                "EmpiricalSourceBundle provenance does not match VerifiedEmpiricalCapability pins",
                error_code="EMPIRICAL_SOURCE_PIN_MISMATCH",
            )
    return capability


class EmpiricalAuthorizationGate:
    """Fail-closed authorization gate (SYNTHETIC_ONLY default; zero raw-string/bool bypasses).

    Rejects:
    - Raw caller-supplied credential strings/booleans (owner_grant_id, trial_reservation_id,
      locked_protocol_sha256, allow_empirical_outcome_construction=True).
    - Caller-asserted is_synthetic_fixture booleans.
    - Unverified or forged capabilities.
    - Any empirical authorization while ML-03B verifier integration is disabled.
    """

    __slots__ = ("_empirical_capability", "_mode")
    _mode: Literal["SYNTHETIC_ONLY", "FUTURE_ML03C_EMPIRICAL"]
    _empirical_capability: VerifiedEmpiricalCapability | None

    def __init__(
        self,
        *,
        mode: Literal["SYNTHETIC_ONLY", "FUTURE_ML03C_EMPIRICAL"] = "SYNTHETIC_ONLY",
        empirical_capability: VerifiedEmpiricalCapability | None = None,
        owner_grant_id: Any = None,
        trial_reservation_id: Any = None,
        locked_protocol_sha256: Any = None,
        allow_empirical_outcome_construction: Any = None,
    ) -> None:
        if any(
            v is not None
            for v in (
                owner_grant_id,
                trial_reservation_id,
                locked_protocol_sha256,
                allow_empirical_outcome_construction,
            )
        ):
            raise OutcomeAccessBlockedError(
                "Caller-supplied credential strings/booleans (owner_grant_id, "
                "trial_reservation_id, locked_protocol_sha256, "
                "allow_empirical_outcome_construction) cannot grant empirical access; "
                "requires an opaque VerifiedEmpiricalCapability minted by a trusted verifier",
                error_code="RAW_CREDENTIAL_FIELDS_PROHIBITED",
            )
        if mode not in ("SYNTHETIC_ONLY", "FUTURE_ML03C_EMPIRICAL"):
            raise OutcomeAccessBlockedError(
                f"Invalid authorization gate mode: {mode!r}",
                error_code="INVALID_AUTH_GATE_MODE",
            )
        if mode == "SYNTHETIC_ONLY":
            if empirical_capability is not None:
                raise OutcomeAccessBlockedError(
                    "SYNTHETIC_ONLY gate cannot hold an empirical_capability",
                    error_code="AMBIGUOUS_AUTH_GATE_CONFIG",
                )
        else:
            # Fail closed immediately on construction for empirical mode without verified capability
            verify_empirical_capability(empirical_capability)

        object.__setattr__(self, "_mode", mode)
        object.__setattr__(self, "_empirical_capability", empirical_capability)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("EmpiricalAuthorizationGate is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("EmpiricalAuthorizationGate is immutable")

    @property
    def mode(self) -> Literal["SYNTHETIC_ONLY", "FUTURE_ML03C_EMPIRICAL"]:
        return self._mode

    @property
    def empirical_capability(self) -> VerifiedEmpiricalCapability | None:
        return self._empirical_capability

    def verify_synthetic_fixture(self, fixture: Any) -> SyntheticFixtureProvenance:
        """Verify controlled synthetic fixture provenance (rejects real-source & raw frames)."""
        if self._mode != "SYNTHETIC_ONLY" or self._empirical_capability is not None:
            raise OutcomeAccessBlockedError(
                "Ambiguous authorization gate: synthetic fixture execution requires SYNTHETIC_ONLY gate",
                error_code="AMBIGUOUS_AUTH_GATE_CONFIG",
            )
        return verify_synthetic_fixture_bundle(fixture)

    def verify_empirical_authorization(
        self,
        source: EmpiricalSourceBundle,
        *,
        capability: VerifiedEmpiricalCapability | None = None,
    ) -> VerifiedEmpiricalCapability:
        """Verify opaque empirical capability & source pin bindings (fail-closed in ML-03B)."""
        if self._mode != "FUTURE_ML03C_EMPIRICAL" and capability is None:
            raise OutcomeAccessBlockedError(
                "Empirical execution blocked under default SYNTHETIC_ONLY authorization gate",
                error_code="SYNTHETIC_ONLY_BLOCKS_EMPIRICAL",
            )
        if (
            self._empirical_capability is not None
            and capability is not None
            and capability is not self._empirical_capability
        ):
            raise OutcomeAccessBlockedError(
                "Ambiguous empirical capabilities supplied to gate and runner",
                error_code="AMBIGUOUS_EMPIRICAL_CAPABILITY",
            )
        resolved = capability if capability is not None else self._empirical_capability
        return verify_empirical_capability(resolved, source=source)

    def assert_target_construction_allowed(
        self,
        *,
        source_bundle: SyntheticFixtureBundle | EmpiricalSourceBundle | None = None,
        empirical_capability: VerifiedEmpiricalCapability | None = None,
        is_synthetic_fixture: bool | None = None,
    ) -> Literal["SYNTHETIC", "EMPIRICAL"]:
        """Lowest-boundary provenance & authorization guard prior to target construction."""
        if is_synthetic_fixture is not None:
            raise OutcomeAccessBlockedError(
                "Caller boolean is_synthetic_fixture is NOT valid provenance proof; "
                "pass an authentic SyntheticFixtureBundle from create_synthetic_pilot_fixture() "
                "or a verified EmpiricalSourceBundle + VerifiedEmpiricalCapability",
                error_code="CALLER_BOOLEAN_PROVENANCE_PROHIBITED",
            )
        if source_bundle is None:
            raise OutcomeAccessBlockedError(
                "Missing source provenance bundle: target construction fails closed",
                error_code="MISSING_SOURCE_PROVENANCE",
            )
        if type(source_bundle) is SyntheticFixtureBundle:
            if empirical_capability is not None:
                raise OutcomeAccessBlockedError(
                    "Ambiguous synthetic fixture combined with empirical_capability",
                    error_code="AMBIGUOUS_PROVENANCE_AND_AUTHORIZATION",
                )
            self.verify_synthetic_fixture(source_bundle)
            return "SYNTHETIC"
        if type(source_bundle) is EmpiricalSourceBundle:
            self.verify_empirical_authorization(source_bundle, capability=empirical_capability)
            return "EMPIRICAL"
        raise OutcomeAccessBlockedError(
            f"Unverified or ambiguous source_bundle type {type(source_bundle).__name__!r}; "
            "target construction fails closed",
            error_code="UNVERIFIED_SOURCE_PROVENANCE",
        )


# ======================================================================================
# Future Empirical Verifier Contract (ML-03C prerequisite schema; integration DISABLED)
# ======================================================================================


@dataclass(frozen=True, slots=True)
class OwnerGrantRecord:
    """Verified Owner Grant record returned by a trusted Owner Grant backend."""

    owner_grant_id: str
    protocol_id: str
    scope: str
    authorized: bool
    single_use: bool
    consumed: bool
    revoked: bool
    issued_at_ms: int
    expires_at_ms: int
    expected_code_commit_sha: str
    expected_protocol_sha256: str
    expected_feature_store_manifest_sha256: str
    expected_feature_registry_manifest_sha256: str
    expected_source_inventory_sha256: str
    grant_signature_verified: bool


@dataclass(frozen=True, slots=True)
class LedgerReservationRecord:
    """Verified reservation snapshot from QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2."""

    ledger_schema: str
    trial_id: str
    run_id: str
    trial_state: str
    run_state: str
    counts_toward_dsr: int
    owner_auth_ref: str
    code_sha256: str
    spec_sha256: str
    dataset_manifest_sha256: str
    access_granted_at_ms: int | None
    access_principal: str | None
    completed_at_ms: int | None
    aborted_at_ms: int | None
    result_sha256: str | None
    trigger_names: tuple[str, ...]
    matching_trial_rows: int
    matching_run_rows: int
    integrity_check_ok: bool
    foreign_key_violations: int


@dataclass(frozen=True, slots=True)
class RuntimePinSnapshot:
    """Live runtime pin snapshot captured by a trusted pin verifier."""

    code_commit_sha: str
    working_tree_clean: bool
    r1_1_prereg_json_sha256: str
    r1_2_1_contract_json_sha256: str
    canonical_manifest_digest: str
    feature_store_manifest_sha256: str
    feature_store_reproducible_content_hash: str
    feature_registry_manifest_sha256: str
    feature_registry_hash: str
    source_inventory_sha256: str
    holdout_cutoff_ms: int
    holdout_locked: bool
    verified_now_ms: int


@dataclass(frozen=True, slots=True)
class EmpiricalAuthorizationRequest:
    """Caller request presented to a future trusted EmpiricalAuthorizationVerifier."""

    owner_grant_id: str
    trial_id: str
    run_id: str
    expected_code_commit_sha: str
    locked_protocol_sha256: str
    source_provenance: EmpiricalSourceProvenance


@dataclass(frozen=True, slots=True)
class EmpiricalPrerequisiteAudit:
    """Non-executable audit summary of verified ML-03C prerequisites.

    Cannot unlock target construction or substitute for VerifiedEmpiricalCapability.
    """

    prerequisites_verified: bool
    capability_minted: Literal[False]
    status: Literal["PREREQUISITES_VERIFIED_VERIFIER_INTEGRATION_DISABLED"]
    owner_grant_id: str
    trial_id: str
    run_id: str
    code_commit_sha: str
    locked_protocol_sha256: str
    canonical_manifest_digest: str
    verified_triggers_count: int


class OwnerGrantVerifierProtocol(Protocol):
    def load_owner_grant(self, owner_grant_id: str) -> OwnerGrantRecord | None: ...


class TrialLedgerV2VerifierProtocol(Protocol):
    def load_trial_reservation(
        self, *, trial_id: str, run_id: str
    ) -> LedgerReservationRecord | None: ...


class RuntimePinVerifierProtocol(Protocol):
    def capture_verified_pins(
        self, source_provenance: EmpiricalSourceProvenance
    ) -> RuntimePinSnapshot | None: ...


class SqliteTrialLedgerV2Reader:
    """Strictly read-only SQLite reader for QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2 test doubles.

    Opens strictly with mode=ro&immutable=1 and PRAGMA query_only=ON; never mutates the DB.
    """

    def __init__(self, sqlite_path: Path | str) -> None:
        self._path = Path(sqlite_path).expanduser().resolve()

    def load_trial_reservation(
        self, *, trial_id: str, run_id: str
    ) -> LedgerReservationRecord | None:
        if not self._path.is_file():
            return None
        uri = f"file:{self._path}?mode=ro&immutable=1"
        con = sqlite3.connect(uri, uri=True)
        try:
            con.execute("PRAGMA query_only = ON")
            con.execute("PRAGMA trusted_schema = OFF")
            integrity_row = con.execute("PRAGMA integrity_check").fetchone()
            integrity_ok = bool(integrity_row and str(integrity_row[0]) == "ok")
            fk_violations = len(con.execute("PRAGMA foreign_key_check").fetchall())
            triggers = tuple(
                str(r[0])
                for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger' ORDER BY name"
                ).fetchall()
            )

            try:
                trial_rows = con.execute(
                    """
                    SELECT trial_id, state, counts_toward_dsr, owner_auth_ref, code_sha256,
                           spec_sha256, dataset_manifest_sha256, access_granted_at_ms,
                           access_principal, completed_at_ms, aborted_at_ms, result_sha256
                    FROM global_trials
                    WHERE trial_id = ?
                    """,
                    (trial_id,),
                ).fetchall()
                run_rows = con.execute(
                    """
                    SELECT run_id, trial_id, state, owner_auth_ref, code_sha256,
                           spec_sha256, dataset_manifest_sha256, access_granted_at_ms,
                           access_principal, completed_at_ms, aborted_at_ms, result_sha256
                    FROM global_trial_runs
                    WHERE trial_id = ? AND run_id = ?
                    """,
                    (trial_id, run_id),
                ).fetchall()
            except sqlite3.OperationalError:
                return None

            if len(trial_rows) != 1 or len(run_rows) != 1:
                return LedgerReservationRecord(
                    ledger_schema=REQUIRED_LEDGER_SCHEMA,
                    trial_id=trial_id,
                    run_id=run_id,
                    trial_state="MISSING_OR_AMBIGUOUS",
                    run_state="MISSING_OR_AMBIGUOUS",
                    counts_toward_dsr=0,
                    owner_auth_ref="",
                    code_sha256="",
                    spec_sha256="",
                    dataset_manifest_sha256="",
                    access_granted_at_ms=None,
                    access_principal=None,
                    completed_at_ms=None,
                    aborted_at_ms=None,
                    result_sha256=None,
                    trigger_names=triggers,
                    matching_trial_rows=len(trial_rows),
                    matching_run_rows=len(run_rows),
                    integrity_check_ok=integrity_ok,
                    foreign_key_violations=fk_violations,
                )

            tr = trial_rows[0]
            rr = run_rows[0]
            # Detect any cross-table mismatch between global_trials and global_trial_runs
            cross_mismatch = (
                tr[3] != rr[3]  # owner_auth_ref
                or tr[4] != rr[4]  # code_sha256
                or tr[5] != rr[5]  # spec_sha256
                or tr[6] != rr[6]  # dataset_manifest_sha256
            )
            return LedgerReservationRecord(
                ledger_schema=REQUIRED_LEDGER_SCHEMA,
                trial_id=str(tr[0]),
                run_id=str(rr[0]),
                trial_state="CROSS_TABLE_MISMATCH" if cross_mismatch else str(tr[1]),
                run_state=str(rr[2]),
                counts_toward_dsr=int(tr[2]),
                owner_auth_ref=str(tr[3]),
                code_sha256=str(tr[4]),
                spec_sha256=str(tr[5]),
                dataset_manifest_sha256=str(tr[6]),
                access_granted_at_ms=int(tr[7]) if tr[7] is not None else None,
                access_principal=str(tr[8]) if tr[8] is not None else None,
                completed_at_ms=int(tr[9]) if tr[9] is not None else None,
                aborted_at_ms=int(tr[10]) if tr[10] is not None else None,
                result_sha256=str(tr[11]) if tr[11] is not None else None,
                trigger_names=triggers,
                matching_trial_rows=1,
                matching_run_rows=1,
                integrity_check_ok=integrity_ok,
                foreign_key_violations=fk_violations,
            )
        finally:
            con.close()


class EmpiricalAuthorizationVerifier:
    """Future trusted verifier contract for ML-03C empirical authorization.

    Validates every prerequisite fail-closed (Owner Grant, atomic Ledger V2 reservation &
    exact trial state, locked protocol SHA-256, code commit pin, feature-store & registry
    manifest pins, approved source inventory, holdout boundary).

    In ML-03B (SYNTHETIC_ONLY / FAIL_CLOSED), capability minting remains permanently disabled
    even when all prerequisite checks succeed against test doubles.
    """

    def __init__(
        self,
        *,
        owner_grant_verifier: OwnerGrantVerifierProtocol,
        ledger_verifier: TrialLedgerV2VerifierProtocol,
        pin_verifier: RuntimePinVerifierProtocol,
    ) -> None:
        self._owner_grant_verifier = owner_grant_verifier
        self._ledger_verifier = ledger_verifier
        self._pin_verifier = pin_verifier

    def validate_prerequisites(
        self, request: EmpiricalAuthorizationRequest
    ) -> EmpiricalPrerequisiteAudit:
        """Exhaustively verify all ML-03C empirical authorization prerequisites fail-closed."""
        if type(request) is not EmpiricalAuthorizationRequest:
            raise OutcomeAccessBlockedError(
                "Invalid EmpiricalAuthorizationRequest object",
                error_code="INVALID_AUTH_REQUEST",
            )
        if not _is_nonempty_nonplaceholder_id(request.owner_grant_id):
            raise OutcomeAccessBlockedError(
                "Missing or placeholder owner_grant_id rejected",
                error_code="INVALID_OWNER_GRANT_ID",
            )
        if not _is_nonempty_nonplaceholder_id(request.trial_id):
            raise OutcomeAccessBlockedError(
                "Missing or placeholder trial_id rejected",
                error_code="INVALID_TRIAL_ID",
            )
        if not _is_nonempty_nonplaceholder_id(request.run_id):
            raise OutcomeAccessBlockedError(
                "Missing or placeholder run_id rejected",
                error_code="INVALID_RUN_ID",
            )
        if not _is_git_commit_sha(request.expected_code_commit_sha):
            raise OutcomeAccessBlockedError(
                "expected_code_commit_sha must be a 40-char lowercase hex git commit SHA",
                error_code="INVALID_CODE_COMMIT_PIN",
            )
        if not _is_sha256_hex(request.locked_protocol_sha256):
            raise OutcomeAccessBlockedError(
                "locked_protocol_sha256 must be a 64-char lowercase hex SHA-256 digest",
                error_code="INVALID_PROTOCOL_SHA256",
            )
        if (
            type(request.source_provenance) is not EmpiricalSourceProvenance
            or request.source_provenance.provenance_kind != "REAL_MARKET_SOURCE"
        ):
            raise OutcomeAccessBlockedError(
                "Missing or invalid EmpiricalSourceProvenance in authorization request",
                error_code="INVALID_SOURCE_PROVENANCE",
            )

        # 1. Verify live runtime pins (code commit, protocol, manifests, source inventory, holdout)
        pins = self._pin_verifier.capture_verified_pins(request.source_provenance)
        if type(pins) is not RuntimePinSnapshot:
            raise OutcomeAccessBlockedError(
                "Trusted RuntimePinSnapshot unavailable",
                error_code="MISSING_RUNTIME_PINS",
            )
        if pins.working_tree_clean is not True:
            raise OutcomeAccessBlockedError(
                "Empirical execution rejected: repository working tree is not clean",
                error_code="DIRTY_WORKING_TREE",
            )
        if not _is_git_commit_sha(pins.code_commit_sha) or (
            pins.code_commit_sha != request.expected_code_commit_sha
        ):
            raise OutcomeAccessBlockedError(
                "Code commit pin mismatch between runtime HEAD and authorization request",
                error_code="CODE_COMMIT_PIN_MISMATCH",
            )
        expected_r1_1 = FROZEN_SOURCE_PINS["r1_1_prereg_json_sha256"]
        expected_r1_2_1 = FROZEN_SOURCE_PINS["r1_2_1_contract_json_sha256"]
        if (
            pins.r1_1_prereg_json_sha256 != expected_r1_1
            or request.locked_protocol_sha256 != expected_r1_1
        ):
            raise OutcomeAccessBlockedError(
                "Locked R1.1 protocol SHA-256 mismatch",
                error_code="PROTOCOL_SHA256_MISMATCH",
            )
        if pins.r1_2_1_contract_json_sha256 != expected_r1_2_1:
            raise OutcomeAccessBlockedError(
                "Locked R1.2.1 Gate 2 contract SHA-256 mismatch",
                error_code="GATE2_CONTRACT_SHA256_MISMATCH",
            )
        if pins.canonical_manifest_digest != CANONICAL_MANIFEST_DIGEST:
            raise OutcomeAccessBlockedError(
                "Canonical 15,300-event manifest digest mismatch",
                error_code="CANONICAL_MANIFEST_DIGEST_MISMATCH",
            )

        sp = request.source_provenance
        if (
            pins.feature_store_manifest_sha256 != FROZEN_SOURCE_PINS["feature_store_manifest_sha256"]
            or sp.feature_store_manifest_sha256 != FROZEN_SOURCE_PINS["feature_store_manifest_sha256"]
            or pins.feature_store_reproducible_content_hash
            != FROZEN_SOURCE_PINS["feature_store_reproducible_content_hash"]
            or sp.feature_store_reproducible_content_hash
            != FROZEN_SOURCE_PINS["feature_store_reproducible_content_hash"]
        ):
            raise OutcomeAccessBlockedError(
                "Feature-store manifest or content hash pin mismatch",
                error_code="FEATURE_STORE_PIN_MISMATCH",
            )
        if (
            pins.feature_registry_manifest_sha256
            != FROZEN_SOURCE_PINS["feature_registry_manifest_sha256"]
            or sp.feature_registry_manifest_sha256
            != FROZEN_SOURCE_PINS["feature_registry_manifest_sha256"]
            or pins.feature_registry_hash != FROZEN_SOURCE_PINS["feature_registry_hash"]
            or sp.feature_registry_hash != FROZEN_SOURCE_PINS["feature_registry_hash"]
        ):
            raise OutcomeAccessBlockedError(
                "Feature-registry manifest or hash pin mismatch",
                error_code="FEATURE_REGISTRY_PIN_MISMATCH",
            )
        if (
            pins.source_inventory_sha256 != FROZEN_SOURCE_PINS["source_inventory_sha256"]
            or sp.source_inventory_sha256 != FROZEN_SOURCE_PINS["source_inventory_sha256"]
        ):
            raise OutcomeAccessBlockedError(
                "Approved source inventory SHA-256 pin mismatch",
                error_code="SOURCE_INVENTORY_PIN_MISMATCH",
            )
        if (
            pins.holdout_locked is not True
            or pins.holdout_cutoff_ms != CANONICAL_HOLDOUT_CUTOFF_MS
            or sp.holdout_cutoff_ms != CANONICAL_HOLDOUT_CUTOFF_MS
        ):
            raise OutcomeAccessBlockedError(
                "Holdout lock or cutoff boundary violation",
                error_code="HOLDOUT_BOUNDARY_VIOLATION",
            )
        if isinstance(pins.verified_now_ms, bool) or not isinstance(pins.verified_now_ms, int) or pins.verified_now_ms <= 0:
            raise OutcomeAccessBlockedError(
                "Missing or invalid verified_now_ms timestamp",
                error_code="INVALID_VERIFIED_CLOCK",
            )

        # 2. Verify actual Owner Grant
        grant = self._owner_grant_verifier.load_owner_grant(request.owner_grant_id)
        if type(grant) is not OwnerGrantRecord:
            raise OutcomeAccessBlockedError(
                f"Owner Grant not found: {request.owner_grant_id!r}",
                error_code="MISSING_OWNER_GRANT",
            )
        if grant.owner_grant_id != request.owner_grant_id:
            raise OutcomeAccessBlockedError(
                "Owner Grant ID mismatch",
                error_code="OWNER_GRANT_ID_MISMATCH",
            )
        if grant.authorized is not True or grant.grant_signature_verified is not True:
            raise OutcomeAccessBlockedError(
                "Owner Grant is not explicitly authorized or signature verification failed",
                error_code="OWNER_GRANT_NOT_AUTHORIZED",
            )
        if grant.single_use is not True:
            raise OutcomeAccessBlockedError(
                "Owner Grant must be single-use",
                error_code="OWNER_GRANT_NOT_SINGLE_USE",
            )
        if grant.revoked is True:
            raise OutcomeAccessBlockedError(
                "Owner Grant has been revoked",
                error_code="OWNER_GRANT_REVOKED",
            )
        if grant.consumed is True:
            raise OutcomeAccessBlockedError(
                "Owner Grant has already been consumed",
                error_code="OWNER_GRANT_CONSUMED",
            )
        if grant.protocol_id != PROTOCOL_ID or grant.scope != REQUIRED_OWNER_GRANT_SCOPE:
            raise OutcomeAccessBlockedError(
                f"Owner Grant protocol/scope mismatch: {grant.protocol_id!r}/{grant.scope!r}",
                error_code="OWNER_GRANT_SCOPE_MISMATCH",
            )
        if (
            isinstance(grant.issued_at_ms, bool)
            or not isinstance(grant.issued_at_ms, int)
            or isinstance(grant.expires_at_ms, bool)
            or not isinstance(grant.expires_at_ms, int)
            or grant.expires_at_ms <= grant.issued_at_ms
            or pins.verified_now_ms < grant.issued_at_ms
            or pins.verified_now_ms >= grant.expires_at_ms
        ):
            raise OutcomeAccessBlockedError(
                "Owner Grant is expired, stale, or not yet valid",
                error_code="OWNER_GRANT_STALE_OR_EXPIRED",
            )
        if grant.expected_code_commit_sha != pins.code_commit_sha:
            raise OutcomeAccessBlockedError(
                "Owner Grant code commit pin does not match verified runtime HEAD",
                error_code="OWNER_GRANT_CODE_PIN_MISMATCH",
            )
        if grant.expected_protocol_sha256 != pins.r1_1_prereg_json_sha256:
            raise OutcomeAccessBlockedError(
                "Owner Grant protocol SHA-256 pin mismatch",
                error_code="OWNER_GRANT_PROTOCOL_PIN_MISMATCH",
            )
        if (
            grant.expected_feature_store_manifest_sha256 != pins.feature_store_manifest_sha256
            or grant.expected_feature_registry_manifest_sha256
            != pins.feature_registry_manifest_sha256
            or grant.expected_source_inventory_sha256 != pins.source_inventory_sha256
        ):
            raise OutcomeAccessBlockedError(
                "Owner Grant data/source manifest pins mismatch",
                error_code="OWNER_GRANT_DATA_PIN_MISMATCH",
            )

        # 3. Verify atomic reservation & exact trial state in QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2
        ledger = self._ledger_verifier.load_trial_reservation(
            trial_id=request.trial_id, run_id=request.run_id
        )
        if type(ledger) is not LedgerReservationRecord:
            raise OutcomeAccessBlockedError(
                f"Atomic trial ledger reservation not found for {request.trial_id!r}/{request.run_id!r}",
                error_code="MISSING_LEDGER_RESERVATION",
            )
        if ledger.ledger_schema != REQUIRED_LEDGER_SCHEMA:
            raise OutcomeAccessBlockedError(
                f"Unexpected trial ledger schema: {ledger.ledger_schema!r}",
                error_code="INVALID_LEDGER_SCHEMA",
            )
        if (
            ledger.integrity_check_ok is not True
            or isinstance(ledger.foreign_key_violations, bool)
            or ledger.foreign_key_violations != 0
        ):
            raise OutcomeAccessBlockedError(
                "Trial ledger integrity or foreign-key verification failed",
                error_code="LEDGER_INTEGRITY_FAILED",
            )
        missing_triggers = REQUIRED_LEDGER_TRIGGER_NAMES - set(ledger.trigger_names)
        if missing_triggers or len(set(ledger.trigger_names)) < len(REQUIRED_LEDGER_TRIGGER_NAMES):
            raise OutcomeAccessBlockedError(
                f"Trial ledger missing mandatory immutability triggers: {sorted(missing_triggers)}",
                error_code="LEDGER_TRIGGERS_INCOMPLETE",
            )
        if (
            isinstance(ledger.matching_trial_rows, bool)
            or isinstance(ledger.matching_run_rows, bool)
            or ledger.matching_trial_rows != 1
            or ledger.matching_run_rows != 1
        ):
            raise OutcomeAccessBlockedError(
                "Missing or ambiguous trial/run reservation rows in QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2 "
                f"(trials={ledger.matching_trial_rows}, runs={ledger.matching_run_rows})",
                error_code="MISSING_OR_AMBIGUOUS_LEDGER_RESERVATION",
            )
        if ledger.trial_id != request.trial_id or ledger.run_id != request.run_id:
            raise OutcomeAccessBlockedError(
                "Ledger reservation trial_id/run_id mismatch",
                error_code="LEDGER_RESERVATION_ID_MISMATCH",
            )
        if ledger.trial_state != REQUIRED_LEDGER_TRIAL_STATE or (
            ledger.run_state != REQUIRED_LEDGER_TRIAL_STATE
        ):
            raise OutcomeAccessBlockedError(
                "Ledger trial/run state must be exact ACCESS_GRANTED in both global_trials and "
                f"global_trial_runs (observed trial={ledger.trial_state!r}, run={ledger.run_state!r})",
                error_code="INVALID_LEDGER_TRIAL_STATE",
            )
        if isinstance(ledger.counts_toward_dsr, bool) or ledger.counts_toward_dsr != 1:
            raise OutcomeAccessBlockedError(
                "Primary empirical trial reservation must have counts_toward_dsr == 1",
                error_code="LEDGER_DSR_COUNT_INVALID",
            )
        if (
            ledger.access_granted_at_ms is None
            or isinstance(ledger.access_granted_at_ms, bool)
            or not isinstance(ledger.access_granted_at_ms, int)
            or ledger.access_granted_at_ms <= 0
            or not _is_nonempty_nonplaceholder_id(ledger.access_principal)
        ):
            raise OutcomeAccessBlockedError(
                "Ledger ACCESS_GRANTED timestamp or principal missing/invalid",
                error_code="LEDGER_ACCESS_GRANT_METADATA_INVALID",
            )
        if (
            ledger.completed_at_ms is not None
            or ledger.aborted_at_ms is not None
            or ledger.result_sha256 is not None
        ):
            raise OutcomeAccessBlockedError(
                "Ledger reservation is already completed/aborted/has result_sha256 (stale reuse blocked)",
                error_code="LEDGER_RESERVATION_STALE_OR_CLOSED",
            )
        if ledger.owner_auth_ref != grant.owner_grant_id:
            raise OutcomeAccessBlockedError(
                "Ledger owner_auth_ref does not match verified Owner Grant ID",
                error_code="LEDGER_OWNER_GRANT_MISMATCH",
            )
        if ledger.code_sha256 != pins.code_commit_sha:
            raise OutcomeAccessBlockedError(
                "Ledger code_sha256 does not match verified runtime code commit",
                error_code="LEDGER_CODE_PIN_MISMATCH",
            )
        if ledger.spec_sha256 != pins.r1_1_prereg_json_sha256:
            raise OutcomeAccessBlockedError(
                "Ledger spec_sha256 does not match locked R1.1 protocol SHA-256",
                error_code="LEDGER_PROTOCOL_PIN_MISMATCH",
            )
        if ledger.dataset_manifest_sha256 != pins.feature_store_manifest_sha256:
            raise OutcomeAccessBlockedError(
                "Ledger dataset_manifest_sha256 does not match pinned feature store manifest",
                error_code="LEDGER_DATASET_PIN_MISMATCH",
            )

        return EmpiricalPrerequisiteAudit(
            prerequisites_verified=True,
            capability_minted=False,
            status="PREREQUISITES_VERIFIED_VERIFIER_INTEGRATION_DISABLED",
            owner_grant_id=grant.owner_grant_id,
            trial_id=ledger.trial_id,
            run_id=ledger.run_id,
            code_commit_sha=pins.code_commit_sha,
            locked_protocol_sha256=pins.r1_1_prereg_json_sha256,
            canonical_manifest_digest=pins.canonical_manifest_digest,
            verified_triggers_count=len(REQUIRED_LEDGER_TRIGGER_NAMES),
        )

    def verify_and_mint_capability(
        self, request: EmpiricalAuthorizationRequest
    ) -> VerifiedEmpiricalCapability:
        """Validate prerequisites, then fail closed while ML-03C integration is disabled.

        No fake trust root exists in ML-03B; this method CANNOT mint a live capability.
        """
        self.validate_prerequisites(request)
        raise OutcomeAccessBlockedError(
            "All prerequisite checks passed against verifier backend, but ML-03C empirical "
            "verifier integration is permanently DISABLED in ML-03B (SYNTHETIC_ONLY / FAIL_CLOSED); "
            "separate future Owner grant and genuine trusted verifier integration are required",
            error_code="EMPIRICAL_VERIFIER_INTEGRATION_DISABLED",
        )
