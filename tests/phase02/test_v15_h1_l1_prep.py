"""Synthetic DEV/WF admission and H1 blinded pairing conformance."""

import os
from dataclasses import replace
from decimal import Decimal as D
from hashlib import sha256

import pytest
from test_v13_exp0_admission_and_funnel import (
    CONTROLLER_KEY,
    OTHER_KEY,
    RUNNER_KEY,
    START,
    SYMBOL,
    bar,
    pin,
)

from quant_research._common import FRAMES, HOUR, ResearchError
from quant_research._database import connection
from quant_research.data_store import APP_ID, DATA_VERSION, DEV_ONLY, SCHEMA
from quant_research.dev_sqlite_projector import build_archive_receipts_ms, project_dev_sqlite
from quant_research.exp0_admission import (
    ADMISSION_DOMAIN,
    DEV_STAGE2A_SCOPE,
    SYNTHETIC_SCOPE,
    AdmissionTrust,
    admit_tape,
    canonical_json,
    canonical_value,
    parse_canonical,
    public_key_bytes,
    series_digest,
    sign_envelope,
    tape_digest,
)
from quant_research.funnel_auditor import (
    BlindedGroup,
    BlindedObservation,
    BlindedOpportunity,
    BlindedPair,
    ExecutionState,
    tally_h1_blinded_execution,
)
from quant_research.multi_horizon_replay import Exp0ReplayRunner
from quant_research.records import Funding, values

CADENCE = 8 * HOUR
GUARD = 120 * HOUR + 2 * FRAMES["5m"]
END = START + GUARD + HOUR


def _project(tmp_path, settlements, *, partition="DEV", **overrides):
    source = tmp_path / "synthetic.sqlite"
    with connection(source, APP_ID, schema=SCHEMA, version=DATA_VERSION) as db:
        db.execute("INSERT INTO store_metadata VALUES ('role', ?)", (DEV_ONLY,))
        for frame in ("4h", "5m"):
            db.execute(
                "INSERT INTO klines VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                values(bar(START, frame)),
            )
        db.executemany("INSERT INTO funding VALUES (?, ?, ?, ?, ?, ?, ?)", map(values, settlements))
    source_digest = sha256(source.read_bytes()).hexdigest()
    options = {
        "cohort": "OFFLINE-FIXTURE",
        "fold": "01",
        "partition": partition,
        "symbols": (SYMBOL,),
        "warmup_start_ms": START - CADENCE,
        "start_ms": START,
        "end_ms": END,
        "holdout_seal": pin("synthetic boundary"),
        "holdout_start_ms": END + GUARD,
        "purge_ms": GUARD,
        "embargo_ms": GUARD,
        "guard_ms": GUARD,
        "previous_partition_end_ms": None if partition == "DEV" else START - 2 * GUARD,
        "bar_frames": ("4h", "5m"),
        "instrument_filters": {
            SYMBOL: {
                "symbol": SYMBOL,
                "instrument": "OFFLINE-BTC",
                "effective_ms": START - CADENCE,
                "available_ms": START - CADENCE,
                "lot": "0.001",
                "tick": "0.1",
            }
        },
    }
    bundle = project_dev_sqlite(source, tmp_path / "projection", **(options | overrides))
    assert sha256(source.read_bytes()).hexdigest() == source_digest
    return bundle


def _funding(event):
    return Funding(SYMBOL, event, event, D("0.0001"), D(100), interval_hours=8)


def _trust(bundle):
    plan = parse_canonical(bundle.plan_bytes)
    return AdmissionTrust(
        "CONTROLLER",
        public_key_bytes(CONTROLLER_KEY),
        "OWNER",
        "RUNNER",
        public_key_bytes(RUNNER_KEY),
        "e" * 40,
        pin("build"),
        bundle.output_root,
        plan["holdout_seal"],
        plan["holdout_start_ms"],
        scope=DEV_STAGE2A_SCOPE,
    )


def _admit(bundle, trust, *, signer=CONTROLLER_KEY, grace=None, **kwargs):
    body = {
        "schema": "EXP0_ADMISSION_V1",
        "scope": DEV_STAGE2A_SCOPE,
        "controller_id": trust.controller_id,
        "owner_ref": trust.owner_ref,
        "runner_id": trust.runner_id,
        "admission_id": "AUTH-V15-SYNTHETIC",
        "valid_from_ms": 100,
        "valid_until_ms": 200,
        "manifest_sha256": bundle.manifest_sha256,
        "partition_plan_sha256": bundle.plan_sha256,
        "source_commit": trust.source_commit,
        "build_digest": trust.build_digest,
        "fidelity": "BAR_MODELED_REPLAY",
        "cutoff": "AVAILABLE_AT_OR_BEFORE_DECISION",
        "input_classes": ["BAR", "FILTERS", "FUNDING"],
        "arms": {
            "CANDIDATE": {
                "spec_sha256": pin("spec"),
                "wrapper_sha256": pin("wrapper"),
                "exit_sha256": pin("exit"),
                "frozen_entry_sha256": None,
            }
        },
        "comparisons": [],
        "scenario_sha256": pin("scenario"),
    }
    if grace != "missing":
        body["receipt_grace"] = (
            {"grace_ms": 1, "max_freshness_ms": FRAMES["15m"]} if grace is None else grace
        )
    return admit_tape(
        trust,
        sign_envelope(ADMISSION_DOMAIN, body, signer),
        bundle.manifest_bytes,
        bundle.plan_bytes,
        now_ms=150,
        **kwargs,
    )


@pytest.mark.parametrize("partition", ["DEV", "WF1"])
def test_dev_bridge_signed_projection_preserves_funding_jitter(tmp_path, partition):
    slots = (START, START + CADENCE, START + 2 * CADENCE)
    settlements = tuple(_funding(slot + delay) for slot, delay in zip(slots, (0, 1, 60_000)))
    bundle = _project(tmp_path, settlements, partition=partition)
    tape = _admit(bundle, _trust(bundle), expected_scenario_sha256=pin("scenario"))
    assert tape.admission.body["scope"] == DEV_STAGE2A_SCOPE
    assert tape.admission.plan["partition"] == partition
    assert tape.admission.manifest["tape_sha256"] == bundle.tape_sha256
    assert tape.admission.body["receipt_grace"]["grace_ms"] == 1
    (market,) = tape.markets
    assert market.funding == settlements
    assert market.slice(slots[-1] + 59_999).funding == settlements[:-1]
    assert market.slice(slots[-1] + 60_000).funding == settlements
    assert build_archive_receipts_ms(tape)[SYMBOL, "5m", START] == START
    funding = next(item for item in tape.admission.manifest["series"] if item["class"] == "FUNDING")
    assert set(slots).isdisjoint(funding["gaps_ms"])
    assert START - CADENCE in funding["gaps_ms"]
    (chunk,) = funding["chunks"]
    assert parse_canonical((bundle.output_root / chunk["id"]).read_bytes()) == canonical_value(
        settlements
    )


@pytest.mark.parametrize(
    ("offsets", "error"),
    [
        ((-1,), "settlement jitter"),
        ((60_001,), "settlement jitter"),
        ((1, 2), "Duplicate nominal DEV funding"),
    ],
)
def test_dev_projector_rejects_invalid_funding_slots(tmp_path, offsets, error):
    with pytest.raises(ResearchError, match=error):
        _project(tmp_path, tuple(_funding(START + offset) for offset in offsets))
    assert not (tmp_path / "projection").exists()


def test_dev_admission_checks_funding_slots_on_independently_signed_chunks(tmp_path):
    bundle = _project(tmp_path, (_funding(START),))
    manifest = parse_canonical(bundle.manifest_bytes)
    funding = next(item for item in manifest["series"] if item["class"] == "FUNDING")
    (chunk,) = funding["chunks"]
    rows = canonical_value((_funding(START + 60_001),))
    raw = canonical_json(rows)
    (bundle.output_root / chunk["id"]).write_bytes(raw)
    chunk["source_sha256"] = sha256(raw).hexdigest()
    funding["series_sha256"] = series_digest(funding, rows)
    manifest["tape_sha256"] = tape_digest(manifest["series"])
    raw_manifest = canonical_json(manifest)
    bundle = replace(
        bundle, manifest_bytes=raw_manifest, manifest_sha256=sha256(raw_manifest).hexdigest()
    )
    with pytest.raises(ResearchError, match="settlement jitter"):
        _admit(bundle, _trust(bundle))


def test_dev_bridge_rejects_wrong_authority_before_projection_open(tmp_path, monkeypatch):
    bundle = _project(tmp_path, ())
    trust = _trust(bundle)
    monkeypatch.setattr(os, "open", lambda *args, **kwargs: pytest.fail("projection opened"))
    with pytest.raises(ResearchError, match="out of scope"):
        _admit(bundle, replace(trust, scope=SYNTHETIC_SCOPE))
    with pytest.raises(ResearchError, match="signature verification failed"):
        _admit(bundle, trust, signer=OTHER_KEY)
    with pytest.raises(ResearchError, match="Execution scenario differs"):
        _admit(bundle, trust, expected_scenario_sha256=pin("different scenario"))
    with pytest.raises(ResearchError, match="synthetic admission trust"):
        Exp0ReplayRunner(trust, RUNNER_KEY, {})


@pytest.mark.parametrize(
    "grace",
    [
        "missing",
        {"grace_ms": 1, "max_freshness_ms": 1},
        {"grace_ms": 0, "max_freshness_ms": 900_001},
    ],
)
def test_dev_bridge_rejects_bad_receipt_grace_before_projection_open(tmp_path, monkeypatch, grace):
    bundle = _project(tmp_path, ())
    monkeypatch.setattr(os, "open", lambda *args, **kwargs: pytest.fail("projection opened"))
    with pytest.raises(ResearchError):
        _admit(bundle, _trust(bundle), grace=grace)


@pytest.mark.parametrize(
    ("anchor_filled", "candidate_filled", "expected_pairs"),
    [(True, True, 1), (True, False, 0), (False, True, 0)],
)
def test_h1_pairs_require_two_complete_legs(anchor_filled, candidate_filled, expected_pairs):
    anchor, candidate = (
        BlindedOpportunity(BlindedGroup("WF1", SYMBOL, arm), pin("opportunity"))
        for arm in ("anchor", "candidate")
    )
    observations = tuple(
        BlindedObservation(
            opportunity, ExecutionState.COMPLETE_FILL, True, pin(opportunity.group.arm)
        )
        if filled
        else BlindedObservation(opportunity, ExecutionState.VERIFIED_NO_FILL)
        for opportunity, filled in ((anchor, anchor_filled), (candidate, candidate_filled))
    )
    anchor_counts, candidate_counts = tally_h1_blinded_execution(
        (anchor, candidate), observations, pairs=(BlindedPair(anchor, candidate),)
    )
    assert anchor_counts.complete_fills == int(anchor_filled)
    assert candidate_counts.complete_fills == int(candidate_filled)
    for counts in (anchor_counts, candidate_counts):
        assert (counts.valid_pairs, counts.invalid_pairs) == (expected_pairs, 1 - expected_pairs)
