"""Archived contract-hash lock for retained ``quant_research.exit_contract``."""

from __future__ import annotations

from quant_research.exit_contract import STAGED_EXIT_CONTRACTS


def test_exit_contract_hashes_match_archive() -> None:
    # Captured by evaluating the contracts at archive/research-1.0-v1.5-final.
    assert {name: contract.contract_hash for name, contract in STAGED_EXIT_CONTRACTS.items()} == {
        "INTRADAY_STAGED_EXIT_V1": "0688f9a8e23af1c9be5d05b7733f50375728fc0a2c724a07e46356cf1101b526",
        "SWING_SHORT_STAGED_EXIT_V1": "e82f67e6c24262132f1cfa14b9c6ecdc11cb4e6d86580aac65a62cdb0035f74b",
        "SWING_MEDIUM_STAGED_EXIT_V1": "eedcd71d810e5a7e2eef4469ca4ccfaa930dcca987212fd3ed3d4a2f5be00103",
        "DONCHIAN_ATR_STAGED_TRAIL_V1": "89d86709a72783c2ac3f400d47ef4a73da74299cbd00e91d7a6b4fa51daf6e88",
        "STUDY2_PURE_RANGE_STAGED_24H_V1": "2cfffe17681a4be26cc89275b76eeedba88be2fa73070e5327543931ff981243",
    }
