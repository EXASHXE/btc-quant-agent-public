"""Adversarial P1-01 fail-closed tests for ML-03B Synthetic vs Empirical execution gate.

Proves (with spies and poisoned sentinels) that:
1. Default runner with omitted provenance/auth fails closed BEFORE target construction.
2. is_synthetic_fixture=True alone cannot authorize caller-provided frames.
3. Arbitrary strings, forged IDs, fabricated public dataclass instances, fake trial
   reservation IDs/protocol hashes, object.__new__ bypasses, env vars, and
   allow_empirical_outcome_construction=True cannot open the empirical path.
4. Controlled synthetic fixture factory works for synthetic-only tests, catches tampering,
   and cannot authorize real-source data.
5. Real-source objects passed to the synthetic path fail closed BEFORE target construction.
6. Future empirical verifier contract checks Owner Grant + atomic QUANT_RESEARCH_GLOBAL_TRIAL_LEDGER_V2
   reservation/state/triggers + locked protocol/code/data/source/holdout pins; missing/stale/
   mismatched/ambiguous values reject; capability minting stays permanently disabled in ML-03B
   with ZERO fake trust root. Uses mocks/isolated tmp_path test doubles ONLY, NEVER the
   authoritative ledger or real feature-store data.
"""

from __future__ import annotations

import copy
import hashlib
import pickle
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from quant_research.ml_research.native import authorization as auth_mod
from quant_research.ml_research.native import evaluation as eval_mod
from quant_research.ml_research.native.authorization import (
    EMPIRICAL_VERIFIER_INTEGRATION_ENABLED,
    REQUIRED_LEDGER_SCHEMA,
    REQUIRED_LEDGER_TRIGGER_NAMES,
    REQUIRED_OWNER_GRANT_SCOPE,
    EmpiricalAuthorizationGate,
    EmpiricalAuthorizationRequest,
    EmpiricalAuthorizationVerifier,
    EmpiricalPrerequisiteAudit,
    EmpiricalSourceBundle,
    EmpiricalSourceProvenance,
    LedgerReservationRecord,
    OwnerGrantRecord,
    RuntimePinSnapshot,
    SqliteTrialLedgerV2Reader,
    SyntheticFixtureBundle,
    SyntheticFixtureProvenance,
    VerifiedEmpiricalCapability,
    create_synthetic_pilot_fixture,
    derive_perturbed_synthetic_fixture,
    verify_empirical_capability,
    verify_synthetic_fixture_bundle,
)
from quant_research.ml_research.native.evaluation import (
    NativePilotRunner,
    construct_unconditional_24h_target,
)
from quant_research.ml_research.native.features import OutcomeAccessBlockedError
from quant_research.ml_research.native.gate2 import CANONICAL_MANIFEST_DIGEST
from quant_research.ml_research.native.protocol import (
    CANONICAL_HOLDOUT_CUTOFF_MS,
    FROZEN_SOURCE_PINS,
    PROTOCOL_ID,
)

_PINNED_CODE_COMMIT = "4628e831212ccc6e925f3da4b69bb94d66cbf6af"
_NOW_MS = 1_796_500_000_000


class _SentinelFrame(pd.DataFrame):
    """Poisoned DataFrame that fails the test immediately if target construction touches it."""

    def iterrows(self) -> Any:  # pragma: no cover - must never be reached
        raise AssertionError("TARGET_CONSTRUCTOR_REACHED: iterrows() called on sentinel frame")


class _SentinelBarsMapping(dict):
    """Poisoned mapping that fails the test immediately if target construction iterates it."""

    def items(self) -> Any:  # pragma: no cover - must never be reached
        raise AssertionError("TARGET_CONSTRUCTOR_REACHED: items() called on sentinel 5m bars")

    def __getitem__(self, key: Any) -> Any:  # pragma: no cover - must never be reached
        raise AssertionError("TARGET_CONSTRUCTOR_REACHED: __getitem__() called on sentinel 5m bars")


def _make_target_spies(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Instrument both public and private target constructors to prove pre-target rejection."""
    counts = {"public_target_calls": 0, "private_target_array_calls": 0}
    orig_public = eval_mod.construct_unconditional_24h_target
    orig_private = eval_mod._compute_unconditional_24h_target_arrays

    def _spy_public(*args: Any, **kwargs: Any) -> Any:
        counts["public_target_calls"] += 1
        return orig_public(*args, **kwargs)

    def _spy_private(*args: Any, **kwargs: Any) -> Any:
        counts["private_target_array_calls"] += 1
        return orig_private(*args, **kwargs)

    monkeypatch.setattr(eval_mod, "construct_unconditional_24h_target", _spy_public)
    monkeypatch.setattr(eval_mod, "_compute_unconditional_24h_target_arrays", _spy_private)
    return counts


def _make_valid_source_provenance() -> EmpiricalSourceProvenance:
    return EmpiricalSourceProvenance(
        feature_store_root="/root/workspace/quant/data/active/hybrid_ml_features/v2",
        feature_store_manifest_sha256=FROZEN_SOURCE_PINS["feature_store_manifest_sha256"],
        feature_store_reproducible_content_hash=FROZEN_SOURCE_PINS[
            "feature_store_reproducible_content_hash"
        ],
        feature_registry_manifest_sha256=FROZEN_SOURCE_PINS["feature_registry_manifest_sha256"],
        feature_registry_hash=FROZEN_SOURCE_PINS["feature_registry_hash"],
        source_inventory_path="/root/workspace/quant/data/active/hybrid_ml/v1/manifests/inventory_v1.json",
        source_inventory_sha256=FROZEN_SOURCE_PINS["source_inventory_sha256"],
        holdout_cutoff_ms=CANONICAL_HOLDOUT_CUTOFF_MS,
    )


def _make_sentinel_real_source_bundle() -> EmpiricalSourceBundle:
    return EmpiricalSourceBundle(
        provenance=_make_valid_source_provenance(),
        panel_df=_SentinelFrame({"symbol": ["BTCUSDT"], "decision_ms": [1_704_067_200_000]}),
        bars_5m_by_symbol=_SentinelBarsMapping({"BTCUSDT": ()}),
        funding_by_symbol={},
        fold_windows=(),
    )


def _make_valid_request() -> EmpiricalAuthorizationRequest:
    return EmpiricalAuthorizationRequest(
        owner_grant_id="OWNER-GRANT-V15-ML03C-20261210-001",
        trial_id="TRIAL-33",
        run_id="RUN-ML03C-20261210-001",
        expected_code_commit_sha=_PINNED_CODE_COMMIT,
        locked_protocol_sha256=FROZEN_SOURCE_PINS["r1_1_prereg_json_sha256"],
        source_provenance=_make_valid_source_provenance(),
    )


def _make_valid_grant() -> OwnerGrantRecord:
    return OwnerGrantRecord(
        owner_grant_id="OWNER-GRANT-V15-ML03C-20261210-001",
        protocol_id=PROTOCOL_ID,
        scope=REQUIRED_OWNER_GRANT_SCOPE,
        authorized=True,
        single_use=True,
        consumed=False,
        revoked=False,
        issued_at_ms=_NOW_MS - 60_000,
        expires_at_ms=_NOW_MS + 3_600_000,
        expected_code_commit_sha=_PINNED_CODE_COMMIT,
        expected_protocol_sha256=FROZEN_SOURCE_PINS["r1_1_prereg_json_sha256"],
        expected_feature_store_manifest_sha256=FROZEN_SOURCE_PINS["feature_store_manifest_sha256"],
        expected_feature_registry_manifest_sha256=FROZEN_SOURCE_PINS[
            "feature_registry_manifest_sha256"
        ],
        expected_source_inventory_sha256=FROZEN_SOURCE_PINS["source_inventory_sha256"],
        grant_signature_verified=True,
    )


def _make_valid_pins() -> RuntimePinSnapshot:
    return RuntimePinSnapshot(
        code_commit_sha=_PINNED_CODE_COMMIT,
        working_tree_clean=True,
        r1_1_prereg_json_sha256=FROZEN_SOURCE_PINS["r1_1_prereg_json_sha256"],
        r1_2_1_contract_json_sha256=FROZEN_SOURCE_PINS["r1_2_1_contract_json_sha256"],
        canonical_manifest_digest=CANONICAL_MANIFEST_DIGEST,
        feature_store_manifest_sha256=FROZEN_SOURCE_PINS["feature_store_manifest_sha256"],
        feature_store_reproducible_content_hash=FROZEN_SOURCE_PINS[
            "feature_store_reproducible_content_hash"
        ],
        feature_registry_manifest_sha256=FROZEN_SOURCE_PINS["feature_registry_manifest_sha256"],
        feature_registry_hash=FROZEN_SOURCE_PINS["feature_registry_hash"],
        source_inventory_sha256=FROZEN_SOURCE_PINS["source_inventory_sha256"],
        holdout_cutoff_ms=CANONICAL_HOLDOUT_CUTOFF_MS,
        holdout_locked=True,
        verified_now_ms=_NOW_MS,
    )


def _make_valid_ledger_record() -> LedgerReservationRecord:
    return LedgerReservationRecord(
        ledger_schema=REQUIRED_LEDGER_SCHEMA,
        trial_id="TRIAL-33",
        run_id="RUN-ML03C-20261210-001",
        trial_state="ACCESS_GRANTED",
        run_state="ACCESS_GRANTED",
        counts_toward_dsr=1,
        owner_auth_ref="OWNER-GRANT-V15-ML03C-20261210-001",
        code_sha256=_PINNED_CODE_COMMIT,
        spec_sha256=FROZEN_SOURCE_PINS["r1_1_prereg_json_sha256"],
        dataset_manifest_sha256=FROZEN_SOURCE_PINS["feature_store_manifest_sha256"],
        access_granted_at_ms=_NOW_MS - 1_000,
        access_principal="ML03C-TRUSTED-RUNNER-001",
        completed_at_ms=None,
        aborted_at_ms=None,
        result_sha256=None,
        trigger_names=tuple(sorted(REQUIRED_LEDGER_TRIGGER_NAMES)),
        matching_trial_rows=1,
        matching_run_rows=1,
        integrity_check_ok=True,
        foreign_key_violations=0,
    )


class _StubOwnerGrantVerifier:
    def __init__(self, record: OwnerGrantRecord | None) -> None:
        self._record = record

    def load_owner_grant(self, owner_grant_id: str) -> OwnerGrantRecord | None:
        return self._record


class _StubLedgerVerifier:
    def __init__(self, record: LedgerReservationRecord | None) -> None:
        self._record = record

    def load_trial_reservation(
        self, *, trial_id: str, run_id: str
    ) -> LedgerReservationRecord | None:
        return self._record


class _StubPinVerifier:
    def __init__(self, snapshot: RuntimePinSnapshot | None) -> None:
        self._snapshot = snapshot

    def capture_verified_pins(
        self, source_provenance: EmpiricalSourceProvenance
    ) -> RuntimePinSnapshot | None:
        return self._snapshot


# ======================================================================================
# 1. Default runner omitted provenance/auth fails closed BEFORE target construction
# ======================================================================================


def test_default_runner_omitted_provenance_fails_closed_before_target_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spies = _make_target_spies(monkeypatch)
    runner = NativePilotRunner()
    assert runner.auth_gate.mode == "SYNTHETIC_ONLY"
    assert EMPIRICAL_VERIFIER_INTEGRATION_ENABLED is False

    with pytest.raises(OutcomeAccessBlockedError) as exc1:
        runner.run_end_to_end()
    assert exc1.value.error_code == "MISSING_SOURCE_PROVENANCE"

    with pytest.raises(OutcomeAccessBlockedError) as exc2:
        runner.run_end_to_end(source_bundle=None)
    assert exc2.value.error_code == "MISSING_SOURCE_PROVENANCE"

    with pytest.raises(OutcomeAccessBlockedError) as exc3:
        construct_unconditional_24h_target()
    assert exc3.value.error_code == "MISSING_SOURCE_PROVENANCE"

    assert spies["public_target_calls"] == 0
    assert spies["private_target_array_calls"] == 0


# ======================================================================================
# 2. is_synthetic_fixture=True alone cannot authorize caller-provided frames
# ======================================================================================


def test_is_synthetic_fixture_boolean_cannot_authorize_caller_frames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spies = _make_target_spies(monkeypatch)
    synth = create_synthetic_pilot_fixture(train_init_bars=48, val_bars_per_fold=12, seed=7)
    poison_df = _SentinelFrame({"symbol": ["BTCUSDT"], "decision_ms": [1_704_067_200_000]})
    poison_bars = _SentinelBarsMapping({"BTCUSDT": ()})
    runner = NativePilotRunner()

    # Old permissive attack #1: caller passes raw frames with omitted is_synthetic_fixture
    with pytest.raises(OutcomeAccessBlockedError) as exc1:
        runner.run_end_to_end(
            panel_df=poison_df,
            bars_5m_by_symbol=poison_bars,
            funding_by_symbol={},
            fold_windows=synth.fold_windows,
            manifest=synth.manifest,
        )
    assert exc1.value.error_code == "RAW_CALLER_FRAMES_PROHIBITED"

    # Old permissive attack #2: caller passes raw frames with is_synthetic_fixture=True
    with pytest.raises(OutcomeAccessBlockedError) as exc2:
        runner.run_end_to_end(
            panel_df=poison_df,
            bars_5m_by_symbol=poison_bars,
            funding_by_symbol={},
            fold_windows=synth.fold_windows,
            manifest=synth.manifest,
            is_synthetic_fixture=True,
        )
    assert exc2.value.error_code == "CALLER_BOOLEAN_PROVENANCE_PROHIBITED"

    # Attack #3: caller passes positional raw frames + is_synthetic_fixture=True to lowest boundary
    with pytest.raises(OutcomeAccessBlockedError) as exc3:
        construct_unconditional_24h_target(
            poison_df,
            poison_bars,
            auth_gate=EmpiricalAuthorizationGate(mode="SYNTHETIC_ONLY"),
            is_synthetic_fixture=True,
        )
    assert exc3.value.error_code == "RAW_CALLER_FRAMES_PROHIBITED"

    # Attack #4: caller passes is_synthetic_fixture=True even alongside a real fixture bundle
    with pytest.raises(OutcomeAccessBlockedError) as exc4:
        construct_unconditional_24h_target(synth, is_synthetic_fixture=True)
    assert exc4.value.error_code == "CALLER_BOOLEAN_PROVENANCE_PROHIBITED"

    # Attack #5: caller calls gate.assert_target_construction_allowed(is_synthetic_fixture=True)
    with pytest.raises(OutcomeAccessBlockedError) as exc5:
        EmpiricalAuthorizationGate().assert_target_construction_allowed(is_synthetic_fixture=True)
    assert exc5.value.error_code == "CALLER_BOOLEAN_PROVENANCE_PROHIBITED"

    assert spies["public_target_calls"] == 0
    assert spies["private_target_array_calls"] == 0


# ======================================================================================
# 3. Forged strings/IDs/booleans/dataclasses/env vars cannot open empirical path
# ======================================================================================


def test_forged_credentials_dataclasses_and_bypass_attempts_blocked_before_target_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spies = _make_target_spies(monkeypatch)
    real_source = _make_sentinel_real_source_bundle()

    # Attack #1: Sol QA reproduced bypass — placeholder strings + allow_empirical_outcome_construction=True
    with pytest.raises(OutcomeAccessBlockedError) as exc1:
        EmpiricalAuthorizationGate(
            mode="FUTURE_ML03C_EMPIRICAL",
            owner_grant_id="fake-owner-grant",
            trial_reservation_id="TRIAL-999",
            locked_protocol_sha256="a" * 64,
            allow_empirical_outcome_construction=True,
        )
    assert exc1.value.error_code == "RAW_CREDENTIAL_FIELDS_PROHIBITED"

    # Attack #2: Real-looking hashes passed as raw strings
    with pytest.raises(OutcomeAccessBlockedError) as exc2:
        EmpiricalAuthorizationGate(
            mode="FUTURE_ML03C_EMPIRICAL",
            owner_grant_id="OWNER-GRANT-V15-ML03C-20261210-001",
            trial_reservation_id="TRIAL-33",
            locked_protocol_sha256=FROZEN_SOURCE_PINS["r1_1_prereg_json_sha256"],
            allow_empirical_outcome_construction=True,
        )
    assert exc2.value.error_code == "RAW_CREDENTIAL_FIELDS_PROHIBITED"

    # Attack #3: Direct public construction of VerifiedEmpiricalCapability
    with pytest.raises(OutcomeAccessBlockedError) as exc3:
        VerifiedEmpiricalCapability()
    assert exc3.value.error_code == "FORGED_EMPIRICAL_CAPABILITY"

    # Attack #4: Fabricated public dataclass masquerading as capability
    @dataclass(frozen=True)
    class FakeCapability:
        owner_grant_id: str = "OWNER-GRANT-V15-ML03C-20261210-001"
        trial_id: str = "TRIAL-33"
        run_id: str = "RUN-ML03C-001"
        allow_empirical_outcome_construction: bool = True

    for fake_cap in (
        FakeCapability(),
        "OWNER-GRANT-V15-ML03C-20261210-001",
        True,
        {"authorized": True},
        None,
    ):
        with pytest.raises(OutcomeAccessBlockedError):
            EmpiricalAuthorizationGate(
                mode="FUTURE_ML03C_EMPIRICAL",
                empirical_capability=fake_cap,  # type: ignore[arg-type]
            )
        with pytest.raises(OutcomeAccessBlockedError):
            NativePilotRunner().run_empirical(real_source, capability=fake_cap)  # type: ignore[arg-type]
        with pytest.raises(OutcomeAccessBlockedError):
            construct_unconditional_24h_target(real_source, empirical_capability=fake_cap)  # type: ignore[arg-type]

    # Attack #5: object.__new__ + object.__setattr__ forging BOTH capability and gate
    forged_cap = object.__new__(VerifiedEmpiricalCapability)
    object.__setattr__(forged_cap, "_protocol_id", PROTOCOL_ID)
    object.__setattr__(forged_cap, "_owner_grant_id", "OWNER-GRANT-V15-ML03C-20261210-001")
    object.__setattr__(forged_cap, "_trial_id", "TRIAL-33")
    object.__setattr__(forged_cap, "_run_id", "RUN-ML03C-001")
    object.__setattr__(forged_cap, "_code_commit_sha", _PINNED_CODE_COMMIT)
    object.__setattr__(
        forged_cap, "_r1_1_prereg_json_sha256", FROZEN_SOURCE_PINS["r1_1_prereg_json_sha256"]
    )
    object.__setattr__(forged_cap, "_canonical_manifest_digest", CANONICAL_MANIFEST_DIGEST)
    object.__setattr__(
        forged_cap,
        "_feature_store_manifest_sha256",
        FROZEN_SOURCE_PINS["feature_store_manifest_sha256"],
    )
    object.__setattr__(
        forged_cap,
        "_feature_store_reproducible_content_hash",
        FROZEN_SOURCE_PINS["feature_store_reproducible_content_hash"],
    )
    object.__setattr__(
        forged_cap,
        "_feature_registry_manifest_sha256",
        FROZEN_SOURCE_PINS["feature_registry_manifest_sha256"],
    )
    object.__setattr__(
        forged_cap, "_feature_registry_hash", FROZEN_SOURCE_PINS["feature_registry_hash"]
    )
    object.__setattr__(
        forged_cap, "_source_inventory_sha256", FROZEN_SOURCE_PINS["source_inventory_sha256"]
    )
    object.__setattr__(forged_cap, "_holdout_cutoff_ms", CANONICAL_HOLDOUT_CUTOFF_MS)

    forged_gate = object.__new__(EmpiricalAuthorizationGate)
    object.__setattr__(forged_gate, "_mode", "FUTURE_ML03C_EMPIRICAL")
    object.__setattr__(forged_gate, "_empirical_capability", forged_cap)

    with pytest.raises(OutcomeAccessBlockedError) as exc5a:
        NativePilotRunner(auth_gate=forged_gate).run_empirical(real_source, capability=forged_cap)
    assert exc5a.value.error_code == "EMPIRICAL_VERIFIER_INTEGRATION_DISABLED"

    with pytest.raises(OutcomeAccessBlockedError) as exc5b:
        construct_unconditional_24h_target(
            real_source, auth_gate=forged_gate, empirical_capability=forged_cap
        )
    assert exc5b.value.error_code == "EMPIRICAL_VERIFIER_INTEGRATION_DISABLED"

    # Attack #6: Environment variables + module attribute toggle CANNOT enable real data!
    monkeypatch.setenv("ML03C_ENABLE_EMPIRICAL", "1")
    monkeypatch.setenv("QUANT_ALLOW_EMPIRICAL", "true")
    monkeypatch.setenv("EMPIRICAL_VERIFIER_INTEGRATION_ENABLED", "1")
    monkeypatch.setattr(auth_mod, "EMPIRICAL_VERIFIER_INTEGRATION_ENABLED", True)
    with pytest.raises(OutcomeAccessBlockedError) as exc6:
        verify_empirical_capability(forged_cap, source=real_source)
    assert exc6.value.error_code == "EMPIRICAL_VERIFIER_INTEGRATION_DISABLED"

    assert spies["public_target_calls"] == 0
    assert spies["private_target_array_calls"] == 0


# ======================================================================================
# 4. Controlled synthetic factory works for synthetic-only & catches tampering/forging
# ======================================================================================


def test_controlled_synthetic_factory_works_and_blocks_forging_tampering_or_real_elevation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = create_synthetic_pilot_fixture(
        train_init_bars=48, val_bars_per_fold=12, signal_strength=1.0, seed=42
    )
    prov = verify_synthetic_fixture_bundle(fixture)
    assert prov.provenance_kind == "CONTROLLED_SYNTHETIC_FIXTURE"
    assert prov.factory_name == "create_synthetic_pilot_fixture"
    assert fixture.manifest.is_canonical is False

    # Valid synthetic-only execution works through separated entrypoint & lowest boundary
    y = construct_unconditional_24h_target(fixture)
    assert len(y) == len(fixture.panel_df)

    runner = NativePilotRunner()
    res = runner.run_synthetic_fixture(fixture, bootstrap_n_boot=100)
    assert res["evaluation_mode"] == "SYNTHETIC_FIXTURE_END_TO_END"
    assert res["provenance_kind"] == "CONTROLLED_SYNTHETIC_FIXTURE"
    assert res["authoritative"] is False
    assert res["gate2_spread"]["authoritative"] is False

    # Now arm spies: every adversarial attack below MUST reject BEFORE target construction
    spies = _make_target_spies(monkeypatch)

    # Synthetic fixture CANNOT execute through empirical entrypoint
    with pytest.raises(OutcomeAccessBlockedError) as exc_emp:
        runner.run_empirical(fixture)  # type: ignore[arg-type]
    assert exc_emp.value.error_code == "SYNTHETIC_FIXTURE_NOT_EMPIRICAL"

    # Direct construction of SyntheticFixtureProvenance or SyntheticFixtureBundle fails closed
    with pytest.raises(OutcomeAccessBlockedError) as exc_prov:
        SyntheticFixtureProvenance(
            fixture_id="SYNTH-FORGED",
            factory_name="fake",
            seed=1,
            signal_strength=0.0,
            train_init_bars=48,
            val_bars_per_fold=12,
            derived_from_fixture_id=None,
            panel_sha256="0" * 64,
            bars_5m_sha256="0" * 64,
            funding_sha256="0" * 64,
            fold_windows_sha256="0" * 64,
            manifest_digest=fixture.manifest.manifest_digest,
        )
    assert exc_prov.value.error_code == "FORGED_SYNTHETIC_PROVENANCE"

    with pytest.raises(OutcomeAccessBlockedError) as exc_bun:
        SyntheticFixtureBundle(
            provenance=fixture.provenance,
            panel_df=fixture.panel_df,
            bars_5m_by_symbol=fixture.bars_5m_by_symbol,
            funding_by_symbol=fixture.funding_by_symbol,
            fold_windows=fixture.fold_windows,
            manifest=fixture.manifest,
        )
    assert exc_bun.value.error_code == "FORGED_SYNTHETIC_FIXTURE_BUNDLE"

    # Subclass & object.__new__ spoofing fail closed
    class SpoofedSyntheticBundle(SyntheticFixtureBundle):
        pass

    spoofed = object.__new__(SpoofedSyntheticBundle)
    with pytest.raises(OutcomeAccessBlockedError) as exc_sub:
        runner.run_synthetic_fixture(spoofed)
    assert exc_sub.value.error_code == "UNVERIFIED_SYNTHETIC_PROVENANCE"

    forged_bun = object.__new__(SyntheticFixtureBundle)
    object.__setattr__(forged_bun, "_provenance", fixture.provenance)
    object.__setattr__(forged_bun, "_panel_df", _SentinelFrame({"symbol": ["BTCUSDT"]}))
    object.__setattr__(forged_bun, "_bars_5m_by_symbol", _SentinelBarsMapping({"BTCUSDT": ()}))
    object.__setattr__(forged_bun, "_funding_by_symbol", fixture.funding_by_symbol)
    object.__setattr__(forged_bun, "_fold_windows", fixture.fold_windows)
    object.__setattr__(forged_bun, "_manifest", fixture.manifest)
    with pytest.raises(OutcomeAccessBlockedError) as exc_new:
        runner.run_synthetic_fixture(forged_bun)
    assert exc_new.value.error_code == "FORGED_SYNTHETIC_FIXTURE_BUNDLE"

    # Copy / deepcopy / pickle prohibited
    for bad_op in (
        lambda: copy.copy(fixture),
        lambda: copy.deepcopy(fixture),
        lambda: pickle.dumps(fixture),
        lambda: copy.copy(fixture.provenance),
        lambda: pickle.dumps(fixture.provenance),
    ):
        with pytest.raises(OutcomeAccessBlockedError):
            bad_op()

    # In-place mutation of internal _panel_df (smuggling real values into synthetic bundle) fails closed
    fixture._panel_df.iloc[0, fixture._panel_df.columns.get_loc("ema_slope_20_atr")] = 99999.0
    with pytest.raises(OutcomeAccessBlockedError) as exc_tamper:
        runner.run_synthetic_fixture(fixture)
    assert exc_tamper.value.error_code == "SYNTHETIC_FIXTURE_TAMPERED"
    with pytest.raises(OutcomeAccessBlockedError) as exc_tamper2:
        construct_unconditional_24h_target(fixture)
    assert exc_tamper2.value.error_code == "SYNTHETIC_FIXTURE_TAMPERED"

    # Mismatched fold_windows override fails closed
    fresh = create_synthetic_pilot_fixture(train_init_bars=48, val_bars_per_fold=12, seed=99)
    with pytest.raises(OutcomeAccessBlockedError) as exc_fw:
        construct_unconditional_24h_target(fresh, fold_windows=fresh.fold_windows[:-1])
    assert exc_fw.value.error_code == "FOLD_WINDOWS_PROVENANCE_MISMATCH"

    assert spies["public_target_calls"] == 0
    assert spies["private_target_array_calls"] == 0


# ======================================================================================
# 5. Real-source object passed to synthetic path fails closed BEFORE target construction
# ======================================================================================


def test_real_source_object_passed_to_synthetic_path_fails_closed_before_target_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spies = _make_target_spies(monkeypatch)
    real_source = _make_sentinel_real_source_bundle()
    runner = NativePilotRunner()

    with pytest.raises(OutcomeAccessBlockedError) as exc1:
        runner.run_synthetic_fixture(real_source)  # type: ignore[arg-type]
    assert exc1.value.error_code == "REAL_SOURCE_REJECTED_IN_SYNTHETIC_PATH"

    with pytest.raises(OutcomeAccessBlockedError) as exc2:
        verify_synthetic_fixture_bundle(real_source)
    assert exc2.value.error_code == "REAL_SOURCE_REJECTED_IN_SYNTHETIC_PATH"

    with pytest.raises(OutcomeAccessBlockedError) as exc3:
        verify_synthetic_fixture_bundle(real_source.provenance)
    assert exc3.value.error_code == "REAL_SOURCE_REJECTED_IN_SYNTHETIC_PATH"

    with pytest.raises(OutcomeAccessBlockedError) as exc4:
        derive_perturbed_synthetic_fixture(real_source, perturb_from_ms=1_704_067_200_000)  # type: ignore[arg-type]
    assert exc4.value.error_code == "REAL_SOURCE_REJECTED_IN_SYNTHETIC_PATH"

    with pytest.raises(OutcomeAccessBlockedError) as exc5:
        runner.run_end_to_end(source_bundle=real_source)
    assert exc5.value.error_code == "SYNTHETIC_ONLY_BLOCKS_EMPIRICAL"

    with pytest.raises(OutcomeAccessBlockedError) as exc6:
        construct_unconditional_24h_target(real_source)
    assert exc6.value.error_code == "SYNTHETIC_ONLY_BLOCKS_EMPIRICAL"

    # Even direct invocation of private _run_verified_pipeline with real_source fails closed
    with pytest.raises(OutcomeAccessBlockedError) as exc7:
        runner._run_verified_pipeline(
            source_bundle=real_source,
            execution_mode="SYNTHETIC",
            empirical_capability=None,
            bootstrap_n_boot=100,
        )
    assert exc7.value.error_code == "SYNTHETIC_ONLY_BLOCKS_EMPIRICAL"

    assert spies["public_target_calls"] == 0
    assert spies["private_target_array_calls"] == 0


# ======================================================================================
# 6. Future empirical verifier contract (mocks/test doubles ONLY; zero fake trust root)
# ======================================================================================


@pytest.mark.parametrize(
    ("case_name", "req_patch", "grant_patch", "ledger_patch", "pins_patch", "expected_code"),
    [
        # Placeholder / malformed request fields
        ("placeholder_grant_id", {"owner_grant_id": "placeholder-grant-123"}, {}, {}, {}, "INVALID_OWNER_GRANT_ID"),
        ("fake_trial_id", {"trial_id": "fake-trial-33"}, {}, {}, {}, "INVALID_TRIAL_ID"),
        ("blank_run_id", {"run_id": "   "}, {}, {}, {}, "INVALID_RUN_ID"),
        ("bad_commit_sha", {"expected_code_commit_sha": "not-a-sha"}, {}, {}, {}, "INVALID_CODE_COMMIT_PIN"),
        ("bad_protocol_sha", {"locked_protocol_sha256": "1234"}, {}, {}, {}, "INVALID_PROTOCOL_SHA256"),
        # Runtime pin failures
        ("missing_pins", {}, {}, {}, None, "MISSING_RUNTIME_PINS"),
        ("dirty_working_tree", {}, {}, {}, {"working_tree_clean": False}, "DIRTY_WORKING_TREE"),
        ("code_commit_mismatch", {}, {}, {}, {"code_commit_sha": "0" * 40}, "CODE_COMMIT_PIN_MISMATCH"),
        ("protocol_sha_mismatch", {}, {}, {}, {"r1_1_prereg_json_sha256": "0" * 64}, "PROTOCOL_SHA256_MISMATCH"),
        ("r121_contract_mismatch", {}, {}, {}, {"r1_2_1_contract_json_sha256": "0" * 64}, "GATE2_CONTRACT_SHA256_MISMATCH"),
        ("manifest_digest_mismatch", {}, {}, {}, {"canonical_manifest_digest": "0" * 64}, "CANONICAL_MANIFEST_DIGEST_MISMATCH"),
        ("feature_store_manifest_mismatch", {}, {}, {}, {"feature_store_manifest_sha256": "0" * 64}, "FEATURE_STORE_PIN_MISMATCH"),
        ("feature_store_content_mismatch", {}, {}, {}, {"feature_store_reproducible_content_hash": "0" * 64}, "FEATURE_STORE_PIN_MISMATCH"),
        ("feature_registry_manifest_mismatch", {}, {}, {}, {"feature_registry_manifest_sha256": "0" * 64}, "FEATURE_REGISTRY_PIN_MISMATCH"),
        ("feature_registry_hash_mismatch", {}, {}, {}, {"feature_registry_hash": "0" * 64}, "FEATURE_REGISTRY_PIN_MISMATCH"),
        ("source_inventory_mismatch", {}, {}, {}, {"source_inventory_sha256": "0" * 64}, "SOURCE_INVENTORY_PIN_MISMATCH"),
        ("holdout_unlocked", {}, {}, {}, {"holdout_locked": False}, "HOLDOUT_BOUNDARY_VIOLATION"),
        ("holdout_cutoff_shifted", {}, {}, {}, {"holdout_cutoff_ms": CANONICAL_HOLDOUT_CUTOFF_MS + 1}, "HOLDOUT_BOUNDARY_VIOLATION"),
        # Owner Grant failures
        ("missing_owner_grant", {}, None, {}, {}, "MISSING_OWNER_GRANT"),
        ("grant_not_authorized", {}, {"authorized": False}, {}, {}, "OWNER_GRANT_NOT_AUTHORIZED"),
        ("grant_sig_unverified", {}, {"grant_signature_verified": False}, {}, {}, "OWNER_GRANT_NOT_AUTHORIZED"),
        ("grant_not_single_use", {}, {"single_use": False}, {}, {}, "OWNER_GRANT_NOT_SINGLE_USE"),
        ("grant_revoked", {}, {"revoked": True}, {}, {}, "OWNER_GRANT_REVOKED"),
        ("grant_consumed", {}, {"consumed": True}, {}, {}, "OWNER_GRANT_CONSUMED"),
        ("grant_wrong_scope", {}, {"scope": "ML03B_BLIND_FEASIBILITY"}, {}, {}, "OWNER_GRANT_SCOPE_MISMATCH"),
        ("grant_expired_stale", {}, {"expires_at_ms": _NOW_MS - 1}, {}, {}, "OWNER_GRANT_STALE_OR_EXPIRED"),
        ("grant_not_yet_valid", {}, {"issued_at_ms": _NOW_MS + 10_000}, {}, {}, "OWNER_GRANT_STALE_OR_EXPIRED"),
        ("grant_code_pin_mismatch", {}, {"expected_code_commit_sha": "1" * 40}, {}, {}, "OWNER_GRANT_CODE_PIN_MISMATCH"),
        ("grant_protocol_pin_mismatch", {}, {"expected_protocol_sha256": "1" * 64}, {}, {}, "OWNER_GRANT_PROTOCOL_PIN_MISMATCH"),
        ("grant_data_pin_mismatch", {}, {"expected_source_inventory_sha256": "1" * 64}, {}, {}, "OWNER_GRANT_DATA_PIN_MISMATCH"),
        # Ledger V2 reservation & state failures
        ("missing_ledger_reservation", {}, {}, None, {}, "MISSING_LEDGER_RESERVATION"),
        ("wrong_ledger_schema", {}, {}, {"ledger_schema": "LEGACY_LEDGER_V1"}, {}, "INVALID_LEDGER_SCHEMA"),
        ("ledger_integrity_failed", {}, {}, {"integrity_check_ok": False}, {}, "LEDGER_INTEGRITY_FAILED"),
        ("ledger_fk_violations", {}, {}, {"foreign_key_violations": 1}, {}, "LEDGER_INTEGRITY_FAILED"),
        ("ledger_missing_trigger", {}, {}, {"trigger_names": tuple(sorted(REQUIRED_LEDGER_TRIGGER_NAMES))[:-1]}, {}, "LEDGER_TRIGGERS_INCOMPLETE"),
        ("ledger_missing_row", {}, {}, {"matching_trial_rows": 0}, {}, "MISSING_OR_AMBIGUOUS_LEDGER_RESERVATION"),
        ("ledger_ambiguous_duplicate_rows", {}, {}, {"matching_trial_rows": 2}, {}, "MISSING_OR_AMBIGUOUS_LEDGER_RESERVATION"),
        ("ledger_ambiguous_run_rows", {}, {}, {"matching_run_rows": 2}, {}, "MISSING_OR_AMBIGUOUS_LEDGER_RESERVATION"),
        ("ledger_state_reserved_only", {}, {}, {"trial_state": "RESERVED", "run_state": "RESERVED"}, {}, "INVALID_LEDGER_TRIAL_STATE"),
        ("ledger_state_completed", {}, {}, {"trial_state": "COMPLETED", "run_state": "COMPLETED"}, {}, "INVALID_LEDGER_TRIAL_STATE"),
        ("ledger_state_aborted", {}, {}, {"trial_state": "ABORTED_NO_ACCESS", "run_state": "ABORTED_NO_ACCESS"}, {}, "INVALID_LEDGER_TRIAL_STATE"),
        ("ledger_state_desync", {}, {}, {"trial_state": "ACCESS_GRANTED", "run_state": "RESERVED"}, {}, "INVALID_LEDGER_TRIAL_STATE"),
        ("ledger_dsr_uncounted", {}, {}, {"counts_toward_dsr": 0}, {}, "LEDGER_DSR_COUNT_INVALID"),
        ("ledger_dsr_bool_trap", {}, {}, {"counts_toward_dsr": True}, {}, "LEDGER_DSR_COUNT_INVALID"),
        ("ledger_rows_bool_trap", {}, {}, {"matching_trial_rows": True}, {}, "MISSING_OR_AMBIGUOUS_LEDGER_RESERVATION"),
        ("ledger_missing_access_ts", {}, {}, {"access_granted_at_ms": None}, {}, "LEDGER_ACCESS_GRANT_METADATA_INVALID"),
        ("ledger_placeholder_principal", {}, {}, {"access_principal": "fake-runner"}, {}, "LEDGER_ACCESS_GRANT_METADATA_INVALID"),
        ("ledger_stale_completed_at", {}, {}, {"completed_at_ms": _NOW_MS - 10}, {}, "LEDGER_RESERVATION_STALE_OR_CLOSED"),
        ("ledger_stale_result_hash", {}, {}, {"result_sha256": "f" * 64}, {}, "LEDGER_RESERVATION_STALE_OR_CLOSED"),
        ("ledger_owner_ref_mismatch", {}, {}, {"owner_auth_ref": "OWNER-GRANT-OTHER-999"}, {}, "LEDGER_OWNER_GRANT_MISMATCH"),
        ("ledger_code_mismatch", {}, {}, {"code_sha256": "2" * 40}, {}, "LEDGER_CODE_PIN_MISMATCH"),
        ("ledger_protocol_mismatch", {}, {}, {"spec_sha256": "2" * 64}, {}, "LEDGER_PROTOCOL_PIN_MISMATCH"),
        ("ledger_dataset_mismatch", {}, {}, {"dataset_manifest_sha256": "2" * 64}, {}, "LEDGER_DATASET_PIN_MISMATCH"),
    ],
)
def test_empirical_verifier_contract_rejects_every_missing_stale_mismatched_or_ambiguous_case(
    case_name: str,
    req_patch: dict[str, Any],
    grant_patch: dict[str, Any] | None,
    ledger_patch: dict[str, Any] | None,
    pins_patch: dict[str, Any] | None,
    expected_code: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spies = _make_target_spies(monkeypatch)
    req = replace(_make_valid_request(), **req_patch) if req_patch else _make_valid_request()
    grant = None if grant_patch is None else replace(_make_valid_grant(), **grant_patch)
    ledger = None if ledger_patch is None else replace(_make_valid_ledger_record(), **ledger_patch)
    pins = None if pins_patch is None else replace(_make_valid_pins(), **pins_patch)

    verifier = EmpiricalAuthorizationVerifier(
        owner_grant_verifier=_StubOwnerGrantVerifier(grant),
        ledger_verifier=_StubLedgerVerifier(ledger),
        pin_verifier=_StubPinVerifier(pins),
    )

    with pytest.raises(OutcomeAccessBlockedError) as exc:
        verifier.verify_and_mint_capability(req)
    assert exc.value.error_code == expected_code, f"case={case_name}: got {exc.value.error_code}"
    assert spies["public_target_calls"] == 0
    assert spies["private_target_array_calls"] == 0


def test_valid_mock_prerequisites_still_cannot_mint_live_capability_in_ml03b(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Zero fake trust root: even when all mock prerequisites match, ML-03B refuses to mint a capability."""
    spies = _make_target_spies(monkeypatch)
    real_source = _make_sentinel_real_source_bundle()
    verifier = EmpiricalAuthorizationVerifier(
        owner_grant_verifier=_StubOwnerGrantVerifier(_make_valid_grant()),
        ledger_verifier=_StubLedgerVerifier(_make_valid_ledger_record()),
        pin_verifier=_StubPinVerifier(_make_valid_pins()),
    )
    req = _make_valid_request()

    audit = verifier.validate_prerequisites(req)
    assert isinstance(audit, EmpiricalPrerequisiteAudit)
    assert audit.prerequisites_verified is True
    assert audit.capability_minted is False
    assert audit.status == "PREREQUISITES_VERIFIED_VERIFIER_INTEGRATION_DISABLED"
    assert audit.verified_triggers_count == 17

    # Audit report is NOT a capability and cannot unlock empirical execution
    with pytest.raises(OutcomeAccessBlockedError):
        NativePilotRunner().run_empirical(real_source, capability=audit)  # type: ignore[arg-type]
    with pytest.raises(OutcomeAccessBlockedError):
        construct_unconditional_24h_target(real_source, empirical_capability=audit)  # type: ignore[arg-type]

    # Capability minting itself fails closed while verifier integration is disabled
    with pytest.raises(OutcomeAccessBlockedError) as exc:
        verifier.verify_and_mint_capability(req)
    assert exc.value.error_code == "EMPIRICAL_VERIFIER_INTEGRATION_DISABLED"

    assert spies["public_target_calls"] == 0
    assert spies["private_target_array_calls"] == 0


# ======================================================================================
# 7. Isolated SQLite Trial Ledger V2 test double (NEVER touches authoritative ledger)
# ======================================================================================


def _create_isolated_ledger_v2_test_double(
    db_path: Path,
    *,
    trial_state: str = "ACCESS_GRANTED",
    run_state: str = "ACCESS_GRANTED",
    omit_one_trigger: bool = False,
) -> None:
    con = sqlite3.connect(db_path)
    try:
        con.executescript(
            """
            CREATE TABLE global_trials (
                trial_id TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                counts_toward_dsr INTEGER NOT NULL,
                owner_auth_ref TEXT NOT NULL,
                code_sha256 TEXT NOT NULL,
                spec_sha256 TEXT NOT NULL,
                dataset_manifest_sha256 TEXT NOT NULL,
                access_granted_at_ms INTEGER,
                access_principal TEXT,
                completed_at_ms INTEGER,
                aborted_at_ms INTEGER,
                result_sha256 TEXT
            ) WITHOUT ROWID;
            CREATE TABLE global_trial_runs (
                run_id TEXT PRIMARY KEY,
                trial_id TEXT NOT NULL,
                state TEXT NOT NULL,
                owner_auth_ref TEXT NOT NULL,
                code_sha256 TEXT NOT NULL,
                spec_sha256 TEXT NOT NULL,
                dataset_manifest_sha256 TEXT NOT NULL,
                access_granted_at_ms INTEGER,
                access_principal TEXT,
                completed_at_ms INTEGER,
                aborted_at_ms INTEGER,
                result_sha256 TEXT
            ) WITHOUT ROWID;
            """
        )
        con.execute(
            """
            INSERT INTO global_trials VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)
            """,
            (
                "TRIAL-33",
                trial_state,
                "OWNER-GRANT-V15-ML03C-20261210-001",
                _PINNED_CODE_COMMIT,
                FROZEN_SOURCE_PINS["r1_1_prereg_json_sha256"],
                FROZEN_SOURCE_PINS["feature_store_manifest_sha256"],
                _NOW_MS - 1_000,
                "ML03C-TRUSTED-RUNNER-001",
            ),
        )
        con.execute(
            """
            INSERT INTO global_trial_runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)
            """,
            (
                "RUN-ML03C-20261210-001",
                "TRIAL-33",
                run_state,
                "OWNER-GRANT-V15-ML03C-20261210-001",
                _PINNED_CODE_COMMIT,
                FROZEN_SOURCE_PINS["r1_1_prereg_json_sha256"],
                FROZEN_SOURCE_PINS["feature_store_manifest_sha256"],
                _NOW_MS - 1_000,
                "ML03C-TRUSTED-RUNNER-001",
            ),
        )
        trig_list = sorted(REQUIRED_LEDGER_TRIGGER_NAMES)
        if omit_one_trigger:
            trig_list = trig_list[:-1]
        for trig_name in trig_list:
            con.execute(
                f"CREATE TRIGGER {trig_name} BEFORE DELETE ON global_trials "
                "BEGIN SELECT RAISE(ABORT, 'immutable'); END;"
            )
        con.commit()
    finally:
        con.close()


def test_sqlite_ledger_v2_reader_on_isolated_test_double_is_readonly_and_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spies = _make_target_spies(monkeypatch)
    req = _make_valid_request()

    # Case A: Isolated test double in ACCESS_GRANTED with all 17 triggers -> passes prerequisites,
    # leaves DB byte-identical, and still fails closed on verify_and_mint_capability
    db_ok = tmp_path / "ledger_ok.sqlite"
    _create_isolated_ledger_v2_test_double(db_ok, trial_state="ACCESS_GRANTED", run_state="ACCESS_GRANTED")
    sha_before = hashlib.sha256(db_ok.read_bytes()).hexdigest()

    verifier_ok = EmpiricalAuthorizationVerifier(
        owner_grant_verifier=_StubOwnerGrantVerifier(_make_valid_grant()),
        ledger_verifier=SqliteTrialLedgerV2Reader(db_ok),
        pin_verifier=_StubPinVerifier(_make_valid_pins()),
    )
    audit = verifier_ok.validate_prerequisites(req)
    assert audit.prerequisites_verified is True
    assert audit.capability_minted is False
    with pytest.raises(OutcomeAccessBlockedError) as exc_disabled:
        verifier_ok.verify_and_mint_capability(req)
    assert exc_disabled.value.error_code == "EMPIRICAL_VERIFIER_INTEGRATION_DISABLED"
    assert hashlib.sha256(db_ok.read_bytes()).hexdigest() == sha_before

    # Case B: RESERVED state rejects
    db_res = tmp_path / "ledger_reserved.sqlite"
    _create_isolated_ledger_v2_test_double(db_res, trial_state="RESERVED", run_state="RESERVED")
    verifier_res = EmpiricalAuthorizationVerifier(
        owner_grant_verifier=_StubOwnerGrantVerifier(_make_valid_grant()),
        ledger_verifier=SqliteTrialLedgerV2Reader(db_res),
        pin_verifier=_StubPinVerifier(_make_valid_pins()),
    )
    with pytest.raises(OutcomeAccessBlockedError) as exc_res:
        verifier_res.verify_and_mint_capability(req)
    assert exc_res.value.error_code == "INVALID_LEDGER_TRIAL_STATE"

    # Case C: Missing trigger rejects
    db_notrig = tmp_path / "ledger_missing_trigger.sqlite"
    _create_isolated_ledger_v2_test_double(db_notrig, omit_one_trigger=True)
    verifier_notrig = EmpiricalAuthorizationVerifier(
        owner_grant_verifier=_StubOwnerGrantVerifier(_make_valid_grant()),
        ledger_verifier=SqliteTrialLedgerV2Reader(db_notrig),
        pin_verifier=_StubPinVerifier(_make_valid_pins()),
    )
    with pytest.raises(OutcomeAccessBlockedError) as exc_trig:
        verifier_notrig.verify_and_mint_capability(req)
    assert exc_trig.value.error_code == "LEDGER_TRIGGERS_INCOMPLETE"

    assert spies["public_target_calls"] == 0
    assert spies["private_target_array_calls"] == 0
