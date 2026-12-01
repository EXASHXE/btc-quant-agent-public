"""Offline preregistered Track C single-look evaluation."""

import argparse
import json
import os
import stat
import sys
from collections import Counter
from hashlib import file_digest
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from xml.etree import ElementTree

from quant_research._common import D, ResearchError, digest, encode, exact, jsonable
from quant_research.baseline_b2 import BaselineB2
from quant_research.data_store import DEV_ONLY, ResearchStore
from quant_research.metrics import r_metrics, run_cost_sensitivity, sharpe_profile
from quant_research.partitions import DEV_NAME, MANIFEST_NAME, read_manifest
from quant_research.registry import ExperimentRegistry
from quant_research.simulator import SimulationConfig, SimulationDataGap, Simulator
from quant_research.track_a.evaluation import (
    CLOSE,
    MODES,
    P2_HASH,
    SYMBOLS,
    _scenarios,
    offline_integrity,
)
from quant_research.track_a.gates import compare_trials, neighborhood_gate
from quant_research.track_b.evaluation import DATASET_HASH, P3A_REPORT_HASH, _verified_report
from quant_research.validation import PACKAGE2_PARTITIONS, package2_plan

from .entry import FLOW_DIAGNOSTIC
from .gates import gates_1_to_5_and_7, reconcile, rslt
from .primitives import PROVENANCE
from .registry import TRACK_C_REGISTRY_PATH, TRACK_C_TRIAL_CAP, TrackCRegistry
from .render import markdown
from .specs import NEIGHBORS, PRIMARY_PARAMETERS, TRACK_C_SLOTS, derive, factories

ROOT = Path(TRACK_C_REGISTRY_PATH).parent
P3 = ROOT / "p3_experiments.sqlite"
HOLDOUT = ROOT / "final_holdout.sqlite"
OUTPUTS = tuple(
    ROOT / name
    for name in (
        "track_c_experiments.sqlite",
        "track_c_report.json",
        "track_c_report.md",
    )
)
MANDATORY_TESTS = (
    "p3_f01_sfp_long_short_mirror_symmetry",
    "rolling_vp_mirror_symmetry_and_volume_conservation",
    "rolling_vp_incremental_matches_stateless_bit_identical",
    "liquidity_pool_causality_and_eq_clustering",
    "zero_lookahead_future_bar_mutation_invariance",
    "f05_missing_taker_buy_volume_and_invalid_volume_fail_closed",
    "f05_missing_oi_byte_identical_and_missing_funding_fail_closed",
    "simulator_post_fill_trailing_watermark_and_dual_modes",
    "separate_registry_16_trial_cap_and_stage2_immutability",
    "rolling_vp_3yr_performance_budget",
    "tc_f01_poc_tie_fail_closed",
    "tc_f02_cache_content_symbol_and_fold_identity",
    "tc_f03_pre_trigger_atr_and_partial_coverage",
    "tc_f05_locked_four_hour_criteria",
    "tc_f05_raw_double_sweep_precedes_directional_filters",
)


def _audit(event, args):
    if event.startswith(("socket.", "subprocess.")):
        raise ResearchError("Network and subprocesses are excluded from the empirical run")
    if event == "sqlite3.connect":
        uri = urlsplit(args[0])
        path = Path(unquote(uri.path))
        allowed = {ROOT / DEV_NAME: "ro", P3: "ro", OUTPUTS[0]: "rwc"}
        mode = parse_qs(uri.query).get("mode", [])
        if (
            uri.scheme != "file"
            or uri.netloc
            or path not in allowed
            or mode not in ([allowed.get(path)], ["ro"])
        ):
            raise ResearchError("SQLite access outside the Track C envelope")
    if event in {"open", "os.listdir", "os.scandir"} and args and isinstance(args[0], (str, bytes)):
        path = Path(os.fsdecode(args[0])).resolve()
        if path == HOLDOUT or {".quant-v080", ".quant-v080-venv", ".hermes"}.intersection(
            path.parts
        ):
            raise ResearchError("Protected path access denied")
        if event == "open" and args[2] & (os.O_WRONLY | os.O_RDWR) and path not in OUTPUTS:
            raise ResearchError("Writes outside the Track C outputs are disallowed")


def _sha(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _holdout_seal():
    info = HOLDOUT.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o444:
        raise ResearchError("Final holdout metadata differs from the sealed file contract")
    return {
        field: getattr(info, f"st_{field}")
        for field in ("dev", "ino", "mode", "size", "atime_ns", "mtime_ns", "ctime_ns")
    }


def _test_cases(path, required):
    if (path.parent / "non-loopback-attempt.log").exists():
        raise ResearchError("Offline preflight logged a non-loopback network attempt")
    cases = tuple(ElementTree.parse(path).getroot().iter("testcase"))
    if len(cases) < required or any(
        case.find(name) is not None for case in cases for name in ("failure", "error", "skipped")
    ):
        raise ResearchError("Offline preflight test evidence is incomplete")
    return {case.get("name", "").split("[")[0] for case in cases}


def _preflight(unified, track_c, radar):
    offline_integrity(unified)
    _test_cases(unified, 314)
    if not {f"test_track_c_{name}" for name in MANDATORY_TESTS} <= _test_cases(
        track_c, len(MANDATORY_TESTS)
    ):
        raise ResearchError("Mandatory preregistered Track C tests are missing")
    _test_cases(radar, 10)
    return {
        tag: {"file": str(path), "sha256": _sha(path)}
        for tag, path in (("baseline", unified), ("track_c", track_c), ("radar", radar))
    }


def _anchor():
    p2, sha = _verified_report(ROOT / "b2_diagnostic.json", P2_HASH)
    track_a, _ = _verified_report(ROOT / "p3_track_a_report.json", P3A_REPORT_HASH)
    anchor = track_a["trials"]["T00"]["scenarios"]
    for name in PACKAGE2_PARTITIONS:
        partition = p2["partitions"][name]
        for mode in MODES:
            source = (
                partition["baseline"]
                if mode == CLOSE
                else next(
                    item
                    for item in partition["comparisons"]["execution"]
                    if item["config"]["execution_mode"] == mode
                    and item["config"]["entry_delay_bars"] == 0
                )
            )
            if source["ledger_hash"] != anchor[mode]["ledger_hashes"][name]:
                raise ResearchError("Accepted anchor evidence does not reconcile")
    kernels = p2["partitions"]["IS"]["strategy"]["spec"]["parameters"]["frozen_kernel_sha256"]
    if dict(BaselineB2().spec.parameters["frozen_kernel_sha256"]) != kernels:
        raise ResearchError("Accepted frozen Core kernels changed")
    row = anchor[CLOSE]["wf_pooled"]
    metrics = {
        key: None if row[key] is None else D(row[key])
        for key in ("net_expectancy_r", "cumulative_net_r", "calmar_r", "max_drawdown_r")
    }
    return p2, {
        "p2_report_hash": P2_HASH,
        "p2_file_sha256": sha,
        "wf_pooled": metrics,
        "frozen_core_kernel_sha256": kernels,
    }


class Evaluation:
    def __init__(self, store, registry):
        self.store = store
        self.registry = registry
        self.trials = {}

    def batch(self, specs):
        makers = factories(specs)
        by_slot = {}
        for slot, factory in makers.items():
            spec = factory().spec
            self.registry.reserve(DATASET_HASH, slot, spec.spec_hash)
            by_slot[slot] = {
                "spec": spec,
                "spec_hash": spec.spec_hash,
                "tag": TRACK_C_SLOTS[slot],
                "simulation_data_gaps": [],
                "cost_sensitivity": {},
                "results": {},
                "signal_funnel": {},
                "sweep_recovery_flow_proxy": {},
            }

        required = {
            frame: max(cfg.warmup[frame] for cfg, _ in specs.values())
            for frame in next(iter(specs.values()))[0].warmup
        }
        for name in PACKAGE2_PARTITIONS:
            print(f"Track C {name} {' '.join(specs)}", file=sys.stderr, flush=True)
            window = package2_plan().select(name)
            _, tapes = self.store.dataset(
                SYMBOLS,
                start_ms=window.start_ms,
                end_ms=window.end_ms,
                warmup_bars=required,
                include_manifest=False,
            )
            config = SimulationConfig(window.start_ms, window.end_ms)
            prepared = Simulator(config).prepare_many(tapes, makers.values())
            for slot, signals in zip(makers, prepared, strict=True):
                trial = by_slot[slot]
                trial["signal_funnel"][name] = dict(
                    Counter(
                        (
                            decision.reasons[0]
                            if decision.code == "FILTER_REJECTED"
                            else decision.code
                        )
                        for decision in signals.decisions
                    )
                )
                trial["sweep_recovery_flow_proxy"][name] = {
                    decision.episode_id: json.loads(reason.removeprefix(FLOW_DIAGNOSTIC))
                    for decision in signals.decisions
                    if decision.code == "EXECUTABLE"
                    for reason in decision.reasons
                    if reason.startswith(FLOW_DIAGNOSTIC)
                }
                for scenario, settings, censor in _scenarios(config):
                    try:
                        result = Simulator(settings, censor_window_entries=censor).run(
                            tapes,
                            prepared=signals,
                        )
                    except SimulationDataGap as exc:
                        trial["simulation_data_gaps"].append(
                            {"window": name, "scenario": scenario, "error": str(exc)},
                        )
                    else:
                        trial["results"].setdefault(scenario, {})[name] = result
                try:
                    trial["cost_sensitivity"][name] = run_cost_sensitivity(
                        tapes,
                        None,
                        config,
                        prepared=signals,
                    )
                except SimulationDataGap as exc:
                    trial["simulation_data_gaps"].append(
                        {"window": name, "scenario": "COST_SENSITIVITY", "error": str(exc)},
                    )

        for slot, trial in by_slot.items():
            self._complete(slot, trial)

    def _complete(self, slot, trial):
        trial["scenarios"] = scenarios = {}
        replay = trial.pop("results")
        for name, _, _ in _scenarios(SimulationConfig(0, 1)):
            results = replay.get(name, {})
            windows = {
                part: r_metrics([results[part]] if part in results else [])
                for part in PACKAGE2_PARTITIONS
            }
            wf = r_metrics(
                [result for part, result in results.items() if part != "IS"],
                inference=name in MODES,
            )
            scenarios[name] = {
                "windows": windows,
                "wf_pooled": wf,
                "spec_hash": trial["spec_hash"],
                "ledger_hashes": {part: result.ledger_hash for part, result in results.items()},
                "execution": {part: result.metadata for part, result in results.items()},
                "is_and_wf_daily_sharpe": sharpe_profile(
                    windows["IS"]["daily_equal_r"] + wf["daily_equal_r"],
                ),
            }
        trial["filter_reasons"] = dict(
            sum((Counter(row) for row in trial["signal_funnel"].values()), start=Counter())
        )
        self.registry.finish(
            slot,
            trial["spec_hash"],
            {
                "scope": "DEVELOPMENT_ONLY",
                "simulation_data_gaps": trial["simulation_data_gaps"],
                "modes": {
                    mode: {
                        "trade_count": scenarios[mode]["wf_pooled"]["trade_count"],
                        "net_expectancy_r": scenarios[mode]["wf_pooled"]["net_expectancy_r"],
                        "is_and_wf_daily_sharpe": scenarios[mode]["is_and_wf_daily_sharpe"][
                            "sharpe"
                        ],
                        "ledger_hashes": scenarios[mode]["ledger_hashes"],
                    }
                    for mode in MODES
                },
            },
        )
        self.trials[slot] = trial

    def wf(self, slot):
        return self.trials[slot]["scenarios"][CLOSE]["wf_pooled"]

    def best(self, slots, *, min_trades):
        return compare_trials(
            {
                slot: self.wf(slot)
                for slot in slots
                if not self.trials[slot]["simulation_data_gaps"]
                and self.wf(slot)["trade_count"] >= min_trades
            }
        )


def _steps(experiment, specs):
    selection = {}
    for key, stage in (
        ("base_c1", ("TC-07", "TC-08")),
        ("base_c2", ("TC-09",)),
        ("base_c3", ("TC-10",)),
    ):
        parent = experiment.best(specs, min_trades=30)
        selection[key] = parent
        if parent is None:
            break
        children = {slot: (derive(slot, specs[parent][0]), parent) for slot in stage}
        experiment.batch(children)
        specs.update(children)
    return selection


@exact
def run(unified, track_c, radar):
    sys.addaudithook(_audit)
    evidence = _preflight(unified, track_c, radar)
    if any(path.exists() or path.is_symlink() for path in OUTPUTS):
        raise ResearchError("Track C requires a new registry and reports")
    holdout = _holdout_seal()
    p3_before = _sha(P3)
    p3_rows = ExperimentRegistry(P3).list_p3(DATASET_HASH)
    reconcile(p3_rows, {})
    p2, anchor = _anchor()
    manifest = read_manifest(ROOT / MANIFEST_NAME)
    store = ResearchStore(ROOT / DEV_NAME)
    split_id = package2_plan().split_id
    tags = store.metadata()
    if (
        tags.get("role") != DEV_ONLY
        or tags.get("split_id") != split_id
        or manifest["manifest_sha256"] != tags.get("full_archive_manifest_sha256")
        or manifest["manifest_sha256"] != p2["full_archive_manifest_sha256"]
        or store.manifest().manifest_hash != DATASET_HASH
    ):
        raise ResearchError("Development archive or frozen split identity differs")
    checks = {
        "offline_preflight": True,
        "accepted_core_kernel_hashes": True,
        "p3_unchanged": True,
        "holdout_untouched": True,
        "offline_audit_hook": True,
    }

    registry = TrackCRegistry(OUTPUTS[0])
    with OUTPUTS[0].open("xb"):
        pass
    experiment = Evaluation(store, registry)
    specs = {slot: (cfg, None) for slot, cfg in PRIMARY_PARAMETERS.items()}
    experiment.batch(specs)
    selection = _steps(experiment, specs)
    initial = reconcile(p3_rows, experiment.trials)
    preliminary = {
        slot: gates_1_to_5_and_7(slot, trial, anchor["wf_pooled"], initial, checks)
        for slot, trial in experiment.trials.items()
    }
    candidate = experiment.best(
        (
            slot
            for slot, gates in preliminary.items()
            if all(gate["status"] == "PASS" for gate in gates.values())
        ),
        min_trades=45,
    )
    selection["robustness_parent"] = candidate
    if candidate:
        experiment.batch(
            {slot: (derive(slot, specs[candidate][0]), candidate) for slot in NEIGHBORS}
        )
    rows = registry.rows()
    if (
        len(rows) > TRACK_C_TRIAL_CAP
        or {row["slot"] for row in rows} != experiment.trials.keys()
        or any(row["state"] != "COMPLETED" for row in rows)
    ):
        raise ResearchError("Track C completed trial ledger did not reconcile")

    p3_after = _sha(P3)
    holdout_after = _holdout_seal()
    if p3_before != p3_after or holdout != holdout_after:
        raise ResearchError("Stage 2 registry or sealed holdout metadata changed")
    final = reconcile(p3_rows, experiment.trials)
    audit = {}
    promoted = None
    for slot, trial in experiment.trials.items():
        gates = gates_1_to_5_and_7(slot, trial, anchor["wf_pooled"], final, checks)
        gates[6] = (
            neighborhood_gate(experiment.wf(slot), [experiment.trials[key] for key in NEIGHBORS])
            if slot == candidate
            else {"status": "NOT_RUN", "checks": {}}
        )
        gates[8] = rslt(
            {
                "one_selected_promotable_candidate": slot == candidate and slot in specs,
                "all_gates_1_through_7": all(gate["status"] == "PASS" for gate in gates.values()),
            }
        )
        if gates[8]["status"] == "PASS":
            promoted = slot
        audit[slot] = {str(key): gates[key] for key in range(1, 9)}

    disposition = (
        "TRACK_C_FINALIST_ELIGIBLE_FOR_SEPARATELY_AUTHORIZED_P4"
        if promoted
        else "NO_CANDIDATE_PROMOTED"
    )
    report = jsonable(
        {
            "schema": "QUANT_RESEARCH_TRACK_C_PREREGISTERED_V1",
            "disposition": disposition,
            "evidence_class": "LOCAL_ARCHIVE_DIAGNOSTIC",
            "provenance": PROVENANCE,
            "split_id": split_id,
            "dataset_manifest_hash": DATASET_HASH,
            "trial_cap": TRACK_C_TRIAL_CAP,
            "trials": experiment.trials,
            "selection": selection,
            "skipped_slots": sorted(set(TRACK_C_SLOTS) - experiment.trials.keys()),
            "dsr_before_robustness": initial,
            "dsr": final,
            "gates": audit,
            "anchor": anchor,
            "frozen_finalist": None
            if promoted is None
            else {
                "slot": promoted,
                "spec_hash": experiment.trials[promoted]["spec_hash"],
                "spec": experiment.trials[promoted]["spec"],
                "split_id": split_id,
                "dataset_manifest_hash": DATASET_HASH,
                "holdout_seal": package2_plan().sealed_metadata(
                    DATASET_HASH,
                    experiment.trials[promoted]["spec_hash"],
                    "IS",
                )["holdout_seal"],
            },
            "integrity": {
                "checks": checks,
                "tests": evidence,
                "p3_sha256_before": p3_before,
                "p3_sha256_after": p3_after,
                "holdout_before": holdout,
                "holdout_after": holdout_after,
                "holdout_access": "METADATA_ONLY",
            },
        }
    )
    report["report_hash"] = digest(report)
    outputs = (encode(report) + "\n", markdown(report))
    for path, content in zip(OUTPUTS[1:], outputs, strict=True):
        with path.open("x", encoding="utf-8") as stream:
            stream.write(content)
    print(disposition, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--unified-xml", type=Path, required=True)
    parser.add_argument("--track-c-xml", type=Path, required=True)
    parser.add_argument("--radar-xml", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    run(args.unified_xml, args.track_c_xml, args.radar_xml)


if __name__ == "__main__":
    main()
