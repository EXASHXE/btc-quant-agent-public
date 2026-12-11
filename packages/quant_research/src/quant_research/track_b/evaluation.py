"""Preregistered Track B evaluation and global Package 3 reconciliation."""

import json
import re
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree

from .._common import D, ResearchError, digest, exact, jsonable, local_path
from ..baseline_b2 import BaselineB2
from ..data_store import DEV_ONLY, ResearchStore
from ..metrics import BOOTSTRAP_BLOCK, BOOTSTRAP_RESAMPLES, BOOTSTRAP_SEED, deflated_sharpe_ratio
from ..partitions import DEV_NAME, MANIFEST_NAME, read_manifest
from ..registry import P3_REGISTRY_PATH, P3_TRIAL_CAP, ExperimentRegistry
from ..report import pretty_json, write_output
from ..track_a.evaluation import CLOSE, MODES, P2_COMMIT, P2_HASH, ROOT, Evaluation
from ..track_a.evaluation import offline_integrity as anchor_offline_integrity
from ..track_a.gates import (
    REQUIRED_BEFORE_NEIGHBORS,
    TRACK_B_THRESHOLDS,
    compare_trials,
    neighborhood_gate,
    promotion_gates,
)
from ..track_a.render import markdown as track_a_markdown
from ..validation import package2_plan
from . import (
    TRACK_B_WARMUP_BARS,
    TrackBTrialOutcome,
    build_robustness_neighbors,
    select_tb04,
    select_tb05,
    select_tb06,
    tb01_core_96h,
    tb02_horizon_72h,
    tb03_horizon_120h,
)

P3A_COMMIT = "7c235697bf1af143ac04667b9d4477847046f5a8"
P3B_COMMIT = "1b676eaaaeef167a11d5730635b9eccdcdff8dab"
MERGE_COMMIT = "d9e4505b276250d5e3d48cdaa929787c00557d3e"
P3A_REPORT_HASH = "369d9fab5c8b2c8afe1d7935884ce18685aca9cb06090e0161486aa96005d24c"
DATASET_HASH = "6fda60d0e61b38e311b99d7115b56bcc784511adf97f20b47d6b456dcdcc203b"
SCHEMA = "QUANT_RESEARCH_TRACK_B_PREREGISTERED_V1"
PRIMARY = {"TB-01": tb01_core_96h, "TB-02": tb02_horizon_72h, "TB-03": tb03_horizon_120h}
TRACK_A_SLOTS = {"T00", *(f"TA-{i:02}" for i in range(1, 7))}
TRACK_B_SLOTS = {*(f"TB-{i:02}" for i in range(1, 7)), *(f"RN-{i:02}" for i in range(5, 9))}
BRANCH = "feat/stage2-p3-combined"
GATE_CONDITIONAL_TRADES = 30


def _git(worktree, *args):
    return subprocess.check_output(
        ["git", "-c", "core.fsmonitor=false", "-C", str(worktree), *args], text=True
    ).strip()


def _regression_evidence(directory):
    directory = local_path(directory)
    worktree = Path(__file__).resolve().parents[5]
    sha = _git(worktree, "rev-parse", "HEAD")
    if _git(worktree, "symbolic-ref", "--short", "HEAD") != BRANCH or _git(
        worktree, "status", "--porcelain=v1"
    ):
        raise ResearchError("Track B evaluation requires the clean integrated branch")
    if _git(worktree, "show", "-s", "--format=%P", MERGE_COMMIT).split() != [
        P3A_COMMIT,
        P3B_COMMIT,
    ]:
        raise ResearchError("Combined branch does not preserve the approved merge parents")
    if _git(worktree, "merge-base", sha, MERGE_COMMIT) != MERGE_COMMIT:
        raise ResearchError("Integration merge is missing from the evaluation commit")
    suites = {}
    research_cases = ()
    expected = {"research": None, "phase01": 171, "phase02": 56}
    for suite, required_count in expected.items():
        xml_path, collect_path = (
            directory / f"{suite}{suffix}" for suffix in (".xml", "-collect.log")
        )
        xml, collected = xml_path.read_bytes(), collect_path.read_bytes()
        cases = tuple(ElementTree.fromstring(xml).iter("testcase"))
        match = re.search(rb"(?m)^(\d+) tests? collected\b", collected)
        if (
            not match
            or not cases
            or len(cases) != int(match[1])
            or (required_count is not None and len(cases) != required_count)
            or any(
                row.find(tag) is not None
                for row in cases
                for tag in ("failure", "error", "skipped")
            )
            or (directory / f"{suite}-non-loopback.log").exists()
        ):
            raise ResearchError(f"Incomplete or unsuccessful combined offline evidence for {suite}")
        if suite == "research":
            research_cases = cases
        suites[suite] = {
            "collected": len(cases),
            "passed": len(cases),
            "junit_path": str(xml_path),
            "junit_sha256": sha256(xml).hexdigest(),
            "collection_path": str(collect_path),
            "collection_sha256": sha256(collected).hexdigest(),
        }
    integrity = anchor_offline_integrity(directory / "research.xml")
    research_names = {row.get("name", "").split("[")[0] for row in research_cases}
    checks = {
        "track_b_actual_simulator_trailing_funding_and_symmetry": "test_p3c_integrated_track_b_watermark_funding_and_partial_targets",
        "track_b_no_lookahead_missing_data_and_oi_invariance": "test_p3c_integrated_missing_oi_funding_kline_and_future_cutoff",
        "track_b_specific_gate_boundaries": "test_p3c_track_b_gate_boundaries",
    }
    if not set(checks.values()) <= research_names:
        raise ResearchError("Track B lacks the combined integration tests")
    return {
        "commit": sha,
        "branch": BRANCH,
        "merge_commit": MERGE_COMMIT,
        "merge_parents": [P3A_COMMIT, P3B_COMMIT],
        "suites": suites,
    }, {**integrity, **dict.fromkeys(checks, True)}


def _verified_report(path, expected_hash):
    raw = path.read_bytes()
    data = json.loads(raw)
    seen = data.get("report_hash")
    if (
        seen != expected_hash
        or digest({key: val for key, val in data.items() if key != "report_hash"}) != seen
    ):
        raise ResearchError(f"Accepted report changed: {path.name}")
    return data, sha256(raw).hexdigest()


def _track_a_rows(rows, accepted):
    frozen = {row["slot"]: row for row in rows if row["slot"] in TRACK_A_SLOTS}
    if set(frozen) != TRACK_A_SLOTS:
        raise ResearchError("The accepted P3A registry does not have its seven completed rows")
    for slot, row in frozen.items():
        recorded = accepted["trials"][slot]
        if row["state"] != "COMPLETED" or row["spec_hash"] != recorded["spec_hash"]:
            raise ResearchError(f"Registry conflict with accepted P3A for {slot}")
        for mode in MODES:
            summary = row["metrics_summary"]["modes"][mode]
            scenario = recorded["scenarios"][mode]
            if (
                summary["ledger_hashes"] != scenario["ledger_hashes"]
                or summary["is_and_wf_daily_sharpe"] != scenario["is_and_wf_daily_sharpe"]["sharpe"]
            ):
                raise ResearchError(
                    f"Registry metrics conflict with accepted P3A for {slot}/{mode}"
                )
    return frozen


def _check_budget(rows, evaluated=None):
    trial_ids = {row["slot"] for row in rows}
    new = trial_ids - TRACK_A_SLOTS
    if (
        not TRACK_A_SLOTS <= trial_ids
        or not new <= TRACK_B_SLOTS
        or len(new) > 10
        or len(trial_ids) - 1 > 16
    ):
        raise ResearchError("Registry conflict with the locked P3C budget")
    if evaluated is not None and set(evaluated) != new:
        raise ResearchError("Registry contains Track B specs outside the executed preregistration")
    if evaluated is not None and any(row["state"] != "COMPLETED" for row in rows):
        raise ResearchError("Global registry contains an incomplete evaluated spec")
    return sorted(new)


def _trial_outcome(experiment, slot):
    trial = experiment.trials[slot]
    wf = experiment.wf(slot)
    return TrackBTrialOutcome(
        slot,
        trial["spec"],
        wf["trade_count"],
        wf["net_expectancy_r"],
        wf["max_drawdown_r"],
    )


def _best_exit(experiment, slots):
    ranked = compare_trials(
        {
            slot: experiment.wf(slot)
            for slot in slots
            if not experiment.trials[slot]["simulation_data_gaps"]
            and experiment.wf(slot)["trade_count"] >= GATE_CONDITIONAL_TRADES
        }
    )
    return _trial_outcome(experiment, ranked) if ranked else None


def _run_conditional(experiment):
    source_counts = {slot: experiment.wf(slot)["trade_count"] for slot in PRIMARY}
    horizon = _best_exit(experiment, PRIMARY)
    if not horizon:
        reason = (
            "No TB-01 through TB-03 primary replay reached 30 WF trades with a complete evaluation"
        )
        return {slot: reason for slot in ("TB-04", "TB-05", "TB-06")}, {
            "primary_wf_counts": source_counts,
            "best_horizon": None,
        }
    tb04 = select_tb04((horizon,))
    experiment.replay_batch({"TB-04": lambda: tb04}, TRACK_B_WARMUP_BARS, track="Track B")
    base = _best_exit(experiment, (*PRIMARY, "TB-04"))
    tb05 = select_tb05((base,))
    experiment.replay_batch({"TB-05": lambda: tb05}, TRACK_B_WARMUP_BARS, track="Track B")
    funding = (
        None
        if experiment.trials["TB-05"]["simulation_data_gaps"]
        else _trial_outcome(experiment, "TB-05")
    )
    tb06 = select_tb06((base,), funding)
    experiment.replay_batch({"TB-06": lambda: tb06}, TRACK_B_WARMUP_BARS, track="Track B")
    return {}, {
        "primary_wf_counts": source_counts,
        "best_horizon": horizon.trial_id,
        "best_exit": base.trial_id,
        "tb06_base": tb06.spec.parameters["parent_trial_id"],
    }


def _decimal_profile(values):
    return {name: D(value) if isinstance(value, str) else value for name, value in values.items()}


def _global_reconciliation(rows, track_a, track_b):
    evaluated = [row for row in rows if row["state"] == "COMPLETED" and row["slot"] != "T00"]
    rows_by_slot = {row["slot"]: row for row in evaluated}
    included = tuple(sorted(rows_by_slot))
    results = {}
    for mode in MODES:
        profiles = {
            slot: _decimal_profile(
                (track_a.get(slot) or track_b[slot])["scenarios"][mode]["is_and_wf_daily_sharpe"]
            )
            for slot in included
        }
        for slot, profile in profiles.items():
            recorded = rows_by_slot[slot]["metrics_summary"]["modes"][mode][
                "is_and_wf_daily_sharpe"
            ]
            if (None if recorded is None else D(recorded)) != profile["sharpe"]:
                raise ResearchError(
                    f"Global DSR encountered a registry Sharpe mismatch for {slot}/{mode}"
                )
        distribution = [profile["sharpe"] for profile in profiles.values()]
        results[mode] = {
            slot: deflated_sharpe_ratio(profile, distribution, len(included))
            for slot, profile in profiles.items()
        }
    return {
        "trial_count_policy": "All completed distinct non-anchor P3 specs, including any non-promotable robustness checks",
        "trial_count": len(included),
        "included_slots": included,
        "dsr_by_mode": results,
        "historical_track_a_dsr": {
            slot: trial["deflated_sharpe_ratio"] for slot, trial in track_a.items() if slot != "T00"
        },
        "limitations": "Trial dependence and sparse return series limit inference. Reconciliation leaves original Track A dispositions and records intact.",
    }


def _gates(experiment, slots, anchor, reconciliation, integrity):
    return {
        slot: promotion_gates(
            experiment.trials[slot],
            anchor,
            reconciliation["dsr_by_mode"][CLOSE][slot],
            integrity=integrity,
            thresholds=TRACK_B_THRESHOLDS,
        )
        for slot in slots
    }


def _assert_offline_access(event, args):
    if event.startswith("socket."):
        raise ResearchError(f"Network access denied during offline Track B: {event}")
    if event == "sqlite3.connect":
        uri = urlsplit(args[0])
        if (
            uri.scheme != "file"
            or uri.netloc
            or unquote(uri.path)
            not in {
                str(ROOT / DEV_NAME),
                P3_REGISTRY_PATH,
            }
        ):
            raise ResearchError(
                "Track B SQLite access is restricted to the development store and global registry"
            )
    if event in {"open", "os.listdir", "os.scandir"} and args and isinstance(args[0], (str, bytes)):
        path = Path(args[0].decode() if isinstance(args[0], bytes) else args[0])
        if "final_holdout.sqlite" in path.parts or {
            ".quant-v080",
            ".quant-v080-venv",
            ".hermes",
        }.intersection(path.parts):
            raise ResearchError("Protected file access denied during Track B")


@exact
def run_track_b(evidence_directory):
    sys.addaudithook(_assert_offline_access)
    integration, integrity = _regression_evidence(evidence_directory)
    root = ROOT
    output_json, output_md = (root / f"p3_track_b_report.{ext}" for ext in ("json", "md"))
    if output_json.exists() or output_md.exists():
        raise ResearchError("Track B report already exists")
    p2, _ = _verified_report(root / "b2_diagnostic.json", P2_HASH)
    historical_a, prior_json_sha = _verified_report(
        root / "p3_track_a_report.json", P3A_REPORT_HASH
    )
    a_md = root / "p3_track_a_report.md"
    prior_md = a_md.read_bytes()
    if (
        prior_md != track_a_markdown(historical_a).encode()
        or historical_a["advancing_track_a_slot"] is not None
    ):
        raise ResearchError("Accepted Track A report differs from preserved Package 3A evidence")
    frozen_kernels = BaselineB2().spec.parameters["frozen_kernel_sha256"]
    approved_kernels = p2["partitions"]["IS"]["strategy"]["spec"]["parameters"][
        "frozen_kernel_sha256"
    ]
    if dict(frozen_kernels) != approved_kernels:
        raise ResearchError("Frozen Core kernel digests differ from Package 2")
    integrity["accepted_frozen_kernel_sha256_match"] = True
    manifest = read_manifest(root / MANIFEST_NAME)
    store = ResearchStore(root / DEV_NAME)
    tags = store.metadata()
    split = package2_plan().split_id
    if (
        tags.get("role") != DEV_ONLY
        or tags.get("split_id") != split
        or tags.get("full_archive_manifest_sha256") != manifest["manifest_sha256"]
        or any(
            report["full_archive_manifest_sha256"] != manifest["manifest_sha256"]
            for report in (p2, historical_a)
        )
        or historical_a["dataset_manifest_hash"] != DATASET_HASH
    ):
        raise ResearchError("Track B expects the approved P2 physical development split")
    registry = ExperimentRegistry(P3_REGISTRY_PATH)
    initial = registry.list_p3(DATASET_HASH)
    _check_budget(initial)
    preserved = _track_a_rows(initial, historical_a)
    budget_before = registry.p3_budget(DATASET_HASH)
    experiment = Evaluation(root, p2, store, manifest, registry)
    if experiment.dataset_hash != DATASET_HASH or store.manifest().manifest_hash != DATASET_HASH:
        raise ResearchError("Track B development hash differs from the locked registry dataset")
    experiment.replay_batch(
        {"T00": BaselineB2, **PRIMARY},
        {**TRACK_B_WARMUP_BARS, "15m": 32, "oi": 32},
        track="Track B",
        preserve_anchor=True,
    )
    if experiment.anchor_hashes != historical_a["anchor_bit_identical"]:
        raise ResearchError("Combined anchor differs from the preserved Track A proof")
    integrity["seven_windows_both_anchor_modes_match_p2"] = True
    skipped, conditional = _run_conditional(experiment)
    primaries = tuple(experiment.trials)
    anchor = _decimal_profile(historical_a["trials"]["T00"]["scenarios"][CLOSE]["wf_pooled"])
    before = _global_reconciliation(
        registry.list_p3(DATASET_HASH), historical_a["trials"], experiment.trials
    )
    preliminary = _gates(experiment, primaries, anchor, before, integrity)
    finalist = compare_trials(
        {
            slot: experiment.wf(slot)
            for slot in primaries
            if all(
                preliminary[slot][number]["status"] == "PASS"
                for number in REQUIRED_BEFORE_NEIGHBORS
            )
        }
    )
    neighborhoods = ()
    if finalist:
        neighborhoods = build_robustness_neighbors(experiment.trials[finalist]["spec"])
        experiment.replay_batch(
            {
                strategy.spec.parameters["trial_id"]: (lambda strategy=strategy: strategy)
                for strategy in neighborhoods
            },
            TRACK_B_WARMUP_BARS,
            track="Track B",
        )
    else:
        skipped.update(
            {f"RN-{idx:02}": "No Track B primary passed gates 1–5 and 7" for idx in range(5, 9)}
        )
    neighbors = tuple(strategy.spec.parameters["trial_id"] for strategy in neighborhoods)
    final_rows = registry.list_p3(DATASET_HASH)
    evaluated = _check_budget(final_rows, experiment.trials)
    if (
        _track_a_rows(final_rows, historical_a) != preserved
        or sha256((root / "p3_track_a_report.json").read_bytes()).hexdigest() != prior_json_sha
        or a_md.read_bytes() != prior_md
    ):
        raise ResearchError("Preserved Track A reports or completed registry rows changed")
    reconciliation = _global_reconciliation(final_rows, historical_a["trials"], experiment.trials)
    gates = _gates(experiment, primaries, anchor, reconciliation, integrity)
    advancing = None
    for slot in primaries:
        gates[slot][6] = (
            neighborhood_gate(experiment.wf(slot), [experiment.trials[rn] for rn in neighbors])
            if slot == finalist
            else {
                "status": "NOT_RUN",
                "reason": "Gate 6 applies to one primary passing gates 1–5 and 7",
            }
        )
        eligible = all(gates[slot][number]["status"] == "PASS" for number in range(1, 8))
        if eligible:
            advancing = slot
        gates[slot][8] = {
            "status": "P4_ELIGIBLE_PENDING_SEPARATE_AUTHORIZATION" if eligible else "INELIGIBLE"
        }
    for slot in neighbors:
        gates[slot] = {n: {"status": "NOT_APPLICABLE"} for n in range(1, 9)}
        gates[slot][8] = {"status": "NON_PROMOTABLE"}
    body = jsonable(
        {
            "schema_version": SCHEMA,
            "track": "TRACK_B",
            "evidence": "LOCAL_ARCHIVE_DIAGNOSTIC",
            "disposition": "TRACK_B_FINALIST_ELIGIBLE_FOR_SEPARATELY_AUTHORIZED_P4"
            if advancing
            else "NO_CANDIDATE_BEATS_B2_V1",
            "advancing_track_b_slot": advancing,
            "frozen_finalist": None
            if not advancing
            else {
                "spec": experiment.trials[advancing]["spec"],
                "spec_hash": experiment.trials[advancing]["spec_hash"],
                "dataset_manifest_hash": DATASET_HASH,
                "split_id": split,
                "holdout_seal": experiment.plan.sealed_metadata(
                    DATASET_HASH, experiment.trials[advancing]["spec_hash"], "IS"
                )["holdout_seal"],
            },
            "integration": integration,
            "integrity_checks": integrity,
            "dataset_manifest_hash": DATASET_HASH,
            "split_id": split,
            "full_archive_manifest_sha256": manifest["manifest_sha256"],
            "anchor": {
                "p2_commit": P2_COMMIT,
                "p2_report_hash": P2_HASH,
                "verified_hashes": experiment.anchor_hashes,
                "wf_pooled": {
                    mode: historical_a["trials"]["T00"]["scenarios"][mode]["wf_pooled"]
                    for mode in MODES
                },
            },
            "track_a_preservation": {
                "historical_disposition": historical_a["disposition"],
                "json_sha256_before_and_after": prior_json_sha,
                "markdown_sha256_before_and_after": sha256(prior_md).hexdigest(),
                "registry_rows_sha256_before_and_after": {
                    slot: digest(row) for slot, row in preserved.items()
                },
            },
            "boundary_evidence": {
                "empirical_database": str(store.path),
                "final_holdout_access": "NONE",
                "operator_state_access": "NONE",
                "external_network_access": "NONE",
                "holdout_state": "SEALED_UNTOUCHED",
                "process_audit": "DENY_SOCKETS_AND_PROTECTED_PATHS_ALLOW_ONLY_DEV_AND_REGISTRY_SQLITE",
            },
            "trials": experiment.trials,
            "gates": {
                slot: {str(n): value for n, value in row.items()} for slot, row in gates.items()
            },
            "pre_neighbor_gates": {
                slot: {str(n): value for n, value in row.items()}
                for slot, row in preliminary.items()
            },
            "track_b_thresholds": TRACK_B_THRESHOLDS,
            "conditional_selection": conditional,
            "skipped_trials": skipped,
            "selected_for_neighbors": finalist,
            "robustness_slots": neighbors,
            "budget_before": budget_before,
            "budget": registry.p3_budget(DATASET_HASH),
            "track_b_evaluated_slots": evaluated,
            "global_registry_cap": P3_TRIAL_CAP,
            "global_dsr_reconciliation": reconciliation,
            "statistics": {
                "test": "NULL_CENTERED_FIXED_LENGTH_CIRCULAR_BLOCK",
                "trade_block_size": BOOTSTRAP_BLOCK,
                "portfolio_block_scored_utc_days": BOOTSTRAP_BLOCK,
                "resamples": BOOTSTRAP_RESAMPLES,
                "seed": BOOTSTRAP_SEED,
                "drawdown": "REALIZED_CASHFLOW_EQUAL_1R",
            },
        }
    )
    result = {**body, "report_hash": digest(body)}
    from .render import markdown

    rendered = markdown(result)
    write_output(output_json, pretty_json(result))
    write_output(output_md, rendered)
    return {
        "disposition": result["disposition"],
        "report_hash": result["report_hash"],
        "budget": result["budget"],
    }
