"""Offline, preregistered Track A evaluation using the single global trial registry."""

import json
import sys
from collections import Counter
from dataclasses import replace
from functools import partial
from pathlib import Path
from xml.etree import ElementTree

from .._common import SYMBOLS, ZERO, D, ResearchError, digest, exact, jsonable
from ..baseline_b2 import BaselineB2
from ..data_store import DEV_ONLY, ResearchStore
from ..metrics import calculate_metrics, deflated_sharpe_ratio, r_metrics, sharpe_profile
from ..partitions import DEV_NAME, MANIFEST_NAME, read_manifest
from ..registry import P3_REGISTRY_PATH, ExperimentRegistry
from ..report import pretty_json, write_output
from ..simulator import CLOSED_5M_REFERENCE as CLOSE
from ..simulator import NEXT_BAR_OPEN as OPEN
from ..simulator import SimulationConfig, SimulationDataGap, Simulator
from ..validation import PACKAGE2_PARTITIONS, package2_plan
from . import PRIMARY, WARMUP, CoreProjection, TrackACalibratedB2, neighbors
from .gates import (
    REQUIRED_BEFORE_NEIGHBORS,
    at_least,
    compare_trials,
    neighborhood_gate,
    promotion_gates,
)

ROOT = Path("/root/.quant-research-data")
P2_HASH = "ead9ec2b5ed79af67745a97784128f9414d6af67eaf26f10e967946b0347fe19"
P2_COMMIT = "71d8265926906975bd0aa25c9c1783cde4754670"
SCHEMA = "QUANT_RESEARCH_TRACK_A_PREREGISTERED_V1"
MODES = (CLOSE, OPEN)


def _scenarios(config):
    slip = replace(config.costs, entry_slippage_bps=D(4), exit_slippage_bps=D(4))
    for mode in MODES:
        mode_config = replace(config, execution_mode=mode)
        yield mode, mode_config, False
        yield mode + "_2X_SLIPPAGE", replace(mode_config, costs=slip), False
        yield mode + "_CENSOR_ENTRIES", mode_config, True
    yield (
        CLOSE + "_ALL_TAKER_2X_SLIPPAGE",
        replace(config, costs=replace(slip, target_liquidity="TAKER")),
        False,
    )


def _verify_anchor(partition, name, result, accepted):
    accepted = accepted["partitions"][partition]
    if name == CLOSE:
        hashes = (accepted["baseline"]["ledger_hash"], accepted["baseline"]["metrics_hash"])
    else:
        row = next(
            item
            for item in accepted["comparisons"]["execution"]
            if item["config"]["execution_mode"] == OPEN and item["config"]["entry_delay_bars"] == 0
        )
        hashes = row["ledger_hash"], digest(row["metrics"])
    actual = result.ledger_hash, digest(calculate_metrics(result))
    if actual != hashes or result.spec_hash != accepted["strategy"]["spec_hash"]:
        raise ResearchError(f"Frozen B2 anchor changed for {partition}/{name}")
    return {"ledger_hash": hashes[0], "p2_metrics_hash": hashes[1]}


def _signal_coordinate(entry):
    return (entry.symbol, entry.signal_id, entry.decision_ms)


def _signals(results):
    return {
        _signal_coordinate(item.intent.entry)
        for result in results
        for item in result.decisions
        if item.intent is not None and item.code == "EXECUTABLE"
    }


def _subset(results, coordinates):
    trades = [
        trade
        for result in results
        for trade in result.trades
        if _signal_coordinate(trade.intent.entry) in coordinates
    ]
    return {
        "signals": len(coordinates),
        "fills": len(trades),
        "fill_rate": D(len(trades)) / len(coordinates) if coordinates else None,
        "conditional_expectancy_r": sum((row.net_r for row in trades), ZERO) / len(trades)
        if trades
        else None,
        "unconditional_expectancy_r": sum((row.net_r for row in trades), ZERO) / len(coordinates)
        if coordinates
        else None,
    }


@exact
def _matched_signals(anchor, candidate, partitions):
    left = [anchor[partition] for partition in partitions if partition in anchor]
    right = [candidate[partition] for partition in partitions if partition in candidate]
    old, new = _signals(left), _signals(right)
    common = old & new
    old_episodes, new_episodes = ({key[:2] for key in coords} for coords in (old, new))
    excluded = {key for key in old if key[:2] not in new_episodes}
    introduced = {key for key in new if key[:2] not in old_episodes}
    reasons = Counter(
        reason
        for result in right
        for row in result.decisions
        if row.code == "FILTER_REJECTED"
        and (row.symbol, row.episode_id) in {key[:2] for key in excluded}
        for reason in row.reasons
    )
    return {
        "match_key": "symbol, episode_id, decision_ms",
        "common_anchor": _subset(left, common),
        "common_candidate": _subset(right, common),
        "newly_filtered_anchor_episodes": _subset(left, excluded),
        "candidate_rejection_reasons": dict(reasons),
        "candidate_only_admitted_episodes": _subset(right, introduced),
        "retimed_anchor_signals": _subset(left, old - common - excluded),
        "retimed_candidate_signals": _subset(right, new - common - introduced),
        "anchor_occupancy_suppressed": sum(result.occupancy_suppression_count for result in left),
        "candidate_occupancy_suppressed": sum(
            result.occupancy_suppression_count for result in right
        ),
        "anchor_canceled_entries": sum(result.canceled_entry_count for result in left),
        "candidate_canceled_entries": sum(result.canceled_entry_count for result in right),
    }


class Evaluation:
    def __init__(self, root, accepted, store, manifest, registry):
        self.root, self.accepted, self.store, self.manifest, self.registry = (
            root,
            accepted,
            store,
            manifest,
            registry,
        )
        self.dataset_hash = accepted["partitions"]["IS"]["dataset_manifest"]["manifest_hash"]
        self.plan = package2_plan()
        self.trials = {}
        self.results = {}
        self.anchor_hashes = {}

    def _reserve(self, slot, factory):
        spec = factory().spec
        self.registry.reserve_p3(
            dataset_manifest_hash=self.dataset_hash, slot=slot, spec_hash=spec.spec_hash
        )
        self.trials[slot] = {
            "spec": spec,
            "spec_hash": spec.spec_hash,
            "scenarios": {},
            "simulation_data_gaps": [],
        }
        self.results[slot] = {}

    def batch(self, calibrations, *, anchor=False):
        projection = CoreProjection()
        factories = {"T00": BaselineB2} if anchor else {}
        factories.update(
            {
                slot: partial(TrackACalibratedB2, cfg, projection=projection)
                for slot, cfg in calibrations.items()
            }
        )
        self.replay_batch(factories, {**WARMUP, "oi": 32 if anchor else 0})

    def replay_batch(self, factories, warmup, *, track="Track A", preserve_anchor=False):
        """Replay reserved candidates and optionally verify T00 without writing its row."""
        for slot, factory in factories.items():
            if slot != "T00" or not preserve_anchor:
                self._reserve(slot, factory)
        if preserve_anchor and "T00" in factories:
            self.results["T00"] = {}
        for partition in PACKAGE2_PARTITIONS:
            print(f"{track} {partition}  {' '.join(factories)}", file=sys.stderr, flush=True)
            window = self.plan.select(partition)
            _, tapes = self.store.dataset(
                SYMBOLS,
                start_ms=window.start_ms,
                end_ms=window.end_ms,
                warmup_bars=warmup,
                include_manifest=False,
            )
            config = SimulationConfig(window.start_ms, window.end_ms)
            prepared = Simulator(config).prepare_many(tapes, factories.values())
            for slot, signals in zip(factories, prepared, strict=True):
                for name, settings, censor in _scenarios(config):
                    if slot == "T00" and preserve_anchor and name not in MODES:
                        continue
                    try:
                        result = Simulator(settings, censor_window_entries=censor).run(
                            tapes, prepared=signals
                        )
                    except SimulationDataGap as exc:
                        if slot == "T00":
                            raise
                        self.trials[slot]["simulation_data_gaps"].append(
                            {"window": partition, "scenario": name, "error": str(exc)}
                        )
                        continue
                    if slot == "T00" and name in MODES:
                        self.anchor_hashes.setdefault(partition, {})[name] = _verify_anchor(
                            partition,
                            name,
                            result,
                            self.accepted,
                        )
                    self.results[slot].setdefault(name, {})[partition] = result
            del tapes

        for slot in factories:
            if slot != "T00" or not preserve_anchor:
                self._summarize(slot)
        if preserve_anchor:
            self.results.pop("T00", None)

    def _summarize(self, slot):
        run = self.trials[slot]
        scenarios = self.results[slot]
        for name, _, _ in _scenarios(SimulationConfig(0, 1)):
            results = scenarios.get(name, {})
            windows = {
                partition: r_metrics([results[partition]])
                if partition in results
                else r_metrics([])
                for partition in PACKAGE2_PARTITIONS
            }
            pooled = r_metrics(
                [result for partition, result in results.items() if partition != "IS"],
                inference=name in MODES,
            )
            run["scenarios"][name] = {
                "windows": windows,
                "wf_pooled": pooled,
                "ledger_hashes": {name: result.ledger_hash for name, result in results.items()},
                "is_and_wf_daily_sharpe": sharpe_profile(
                    windows["IS"]["daily_equal_r"] + pooled["daily_equal_r"]
                ),
                "spec_hash": run["spec_hash"],
            }
        if slot in ("TA-01", "TA-02"):
            run["matched_signal_attribution"] = {
                mode: {
                    label: _matched_signals(
                        self.results["T00"][mode], scenarios.get(mode, {}), partitions
                    )
                    for label, partitions in (
                        ("IS", ("IS",)),
                        ("WF_POOLED", PACKAGE2_PARTITIONS[1:]),
                    )
                }
                for mode in MODES
            }
        run["signal_funnel"] = {
            partition: dict(Counter(row.code for row in result.decisions))
            for partition, result in scenarios.get(CLOSE, {}).items()
        }
        run["filter_reasons"] = dict(
            Counter(
                reason
                for result in scenarios.get(CLOSE, {}).values()
                for row in result.decisions
                if row.code == "FILTER_REJECTED"
                for reason in row.reasons
            )
        )
        self.registry.finish_p3(
            dataset_manifest_hash=self.dataset_hash,
            slot=slot,
            spec_hash=run["spec_hash"],
            metrics_summary={
                "scope": "DEVELOPMENT_ONLY",
                "simulation_data_gaps": run["simulation_data_gaps"],
                "modes": {
                    mode: {
                        "trade_count": run["scenarios"][mode]["wf_pooled"]["trade_count"],
                        "net_expectancy_r": run["scenarios"][mode]["wf_pooled"]["net_expectancy_r"],
                        "is_and_wf_daily_sharpe": run["scenarios"][mode]["is_and_wf_daily_sharpe"][
                            "sharpe"
                        ],
                        "ledger_hashes": run["scenarios"][mode]["ledger_hashes"],
                    }
                    for mode in MODES
                },
            },
        )

    def wf(self, slot):
        return self.trials[slot]["scenarios"][CLOSE]["wf_pooled"]

    def gates(self, slot, integrity):
        rows = [
            row
            for row in self.registry.list_p3(self.dataset_hash)
            if row["slot"] != "T00" and row["state"] == "COMPLETED"
        ]
        observed = [
            row["metrics_summary"].get("modes", {}).get(CLOSE, {}).get("is_and_wf_daily_sharpe")
            for row in rows
        ]
        dsr = deflated_sharpe_ratio(
            self.trials[slot]["scenarios"][CLOSE]["is_and_wf_daily_sharpe"],
            [D(value) for value in observed if value is not None],
            len(rows),
        )
        self.trials[slot]["deflated_sharpe_ratio"] = dsr
        return promotion_gates(self.trials[slot], self.wf("T00"), dsr, integrity=integrity)


@exact
def _conditional(evaluation):
    skipped = {}
    baseline = evaluation.wf("T00")
    anchor_e = baseline["net_expectancy_r"]
    drawdown = baseline["max_drawdown_r"]
    exits = {
        slot: evaluation.wf(slot)
        for slot in ("TA-01", "TA-02", "TA-03")
        if not evaluation.trials[slot]["simulation_data_gaps"]
    }
    better = any(
        row["net_expectancy_r"] is not None and row["net_expectancy_r"] > anchor_e
        for row in exits.values()
    )
    selected = compare_trials(
        {slot: row for slot, row in exits.items() if row["max_drawdown_r"] <= D("1.15") * drawdown}
    )
    best = PRIMARY[selected] if selected else None
    daily = at_least(evaluation.wf("TA-04")["net_expectancy_r"], anchor_e)
    combos = {}
    if better and daily and best:
        combos["TA-07"] = replace(best, daily_alignment=True)
    else:
        skipped["TA-07"] = (
            "Exit outperformance, risk eligibility, and daily-alignment admission required"
        )
    filters = {}
    for slot in ("TA-05", "TA-06"):
        row = evaluation.wf(slot)
        admissible = (
            at_least(row["net_expectancy_r"], anchor_e + D("0.03"))
            or (
                at_least(row["net_expectancy_r"], anchor_e)
                and row["max_drawdown_r"] <= D("0.85") * drawdown
            )
        ) and not evaluation.trials[slot]["simulation_data_gaps"]
        filters[slot] = admissible
    # TA-08 is locked to the TA-07 composition when TA-07 is admitted,
    # otherwise to a strictly better risk-eligible exit if TA-04 failed.
    base = combos.get("TA-07")
    if (
        base is None
        and not daily
        and selected
        and evaluation.wf(selected)["net_expectancy_r"] > anchor_e
    ):
        base = best
    if any(filters.values()) and base:
        combos["TA-08"] = replace(base, funding_veto=filters["TA-05"], vol_gate=filters["TA-06"])
    else:
        skipped["TA-08"] = "Passing factor and a preregistered base required"
    return (
        combos,
        skipped,
        {
            "best_exit": selected,
            "better_exit_exists": better,
            "daily_alignment_gate": daily,
            "passing_factors": filters,
        },
    )


def offline_integrity(junit_path):
    root = ElementTree.parse(junit_path).getroot()
    cases = tuple(root.iter("testcase"))
    if not cases or any(
        row.find("failure") is not None or row.find("error") is not None for row in cases
    ):
        raise ResearchError("Track A requires a passing offline test suite")
    passed = {row.get("name", "").split("[")[0] for row in cases if row.find("skipped") is None}
    required = {
        "p2_anchor_regression": "test_p2_anchor_ledger_metrics_byte_identity",
        "causal_trailing_test": "test_p3_trailing_post_fill_watermark_and_next_bar",
        "track_a_32_bar_core_isolation": "test_track_a_core_32bar_isolation",
        "missing_oi_and_funding_tests": "test_track_a_missing_oi_and_funding_fail_closed",
        "future_bar_mutation_invariance": "test_track_a_future_bar_mutation_invariance",
        "global_registry_cap_test": "test_p3_registry_cap_and_same_spec_reuse",
        "centered_statistics_test": "test_p3_centered_block_bootstrap_and_dsr_edges",
        "end_of_window_censoring_test": "test_p3_boundary_censoring_and_calendar_cash_flow",
    }
    if not set(required.values()) <= passed:
        raise ResearchError("Track A required offline test evidence is incomplete")
    return dict.fromkeys(required, True)


@exact
def run_track_a(integrity):
    root = ROOT
    for name in ("p3_track_a_report.json", "p3_track_a_report.md"):
        if (root / name).exists():
            raise ResearchError("Track A report already exists")
    accepted = json.loads((root / "b2_diagnostic.json").read_text(encoding="utf-8"))
    if (
        accepted.get("report_hash") != P2_HASH
        or digest({key: value for key, value in accepted.items() if key != "report_hash"})
        != P2_HASH
    ):
        raise ResearchError("Accepted P2 anchor report hash mismatch")
    current_kernels = BaselineB2().spec.parameters["frozen_kernel_sha256"]
    accepted_kernels = accepted["partitions"]["IS"]["strategy"]["spec"]["parameters"][
        "frozen_kernel_sha256"
    ]
    if dict(current_kernels) != accepted_kernels:
        raise ResearchError("Frozen Core kernel SHA-256 changed")
    integrity = {**integrity, "accepted_frozen_kernel_sha256_match": True}
    manifest = read_manifest(root / MANIFEST_NAME)
    store = ResearchStore(root / DEV_NAME)
    tags = store.metadata()
    if (
        tags.get("role") != DEV_ONLY
        or tags.get("split_id") != package2_plan().split_id
        or accepted["full_archive_manifest_sha256"] != manifest["manifest_sha256"]
        or tags.get("full_archive_manifest_sha256") != manifest["manifest_sha256"]
    ):
        raise ResearchError("Development store or locked split differs from P2")
    experiment = Evaluation(root, accepted, store, manifest, ExperimentRegistry(P3_REGISTRY_PATH))
    if store.manifest().manifest_hash != experiment.dataset_hash:
        raise ResearchError("Development content manifest differs from the accepted P2 dataset")
    experiment.batch(PRIMARY, anchor=True)
    combos, skipped, selection = _conditional(experiment)
    if combos:
        experiment.batch(combos)
    calibrations = {**PRIMARY, **combos}
    before = {slot: experiment.gates(slot, integrity) for slot in calibrations}
    finalist = compare_trials(
        {
            slot: experiment.wf(slot)
            for slot, gates in before.items()
            if all(gates[gate]["status"] == "PASS" for gate in REQUIRED_BEFORE_NEIGHBORS)
        }
    )
    robust = {}
    neighbor_blocker = None
    if finalist and calibrations[finalist].hours == 48:
        neighbor_blocker = (
            "The draft's 36h and 60h neighbors change the 48h horizon by 25%, "
            "beyond the forwarded 15–20% bound"
        )
    elif finalist:
        robust = {
            f"RN-{index:02}": cfg for index, cfg in enumerate(neighbors(calibrations[finalist]), 1)
        }
        if robust:
            experiment.batch(robust)
    final_gates = {slot: experiment.gates(slot, integrity) for slot in calibrations}
    advancing = None
    for slot, gates in final_gates.items():
        if slot == finalist:
            gates[6] = neighborhood_gate(
                experiment.wf(slot), [experiment.trials[name] for name in robust]
            )
            if neighbor_blocker:
                gates[6]["reason"] = neighbor_blocker
            elif len(robust) < 4:
                gates[6]["reason"] = (
                    "Preregistration names no second neighbor axis for a static horizon-only finalist"
                )
        else:
            gates[6] = {
                "status": "NOT_RUN",
                "reason": "Track A has at most one eligible finalist for robustness",
            }
        if all(gates[gate]["status"] == "PASS" for gate in range(1, 8)):
            advancing = slot
        gates[8] = {"status": "TRACK_B_PENDING" if advancing == slot else "INELIGIBLE"}
    body = jsonable(
        {
            "schema_version": SCHEMA,
            "evidence": "LOCAL_ARCHIVE_DIAGNOSTIC",
            "disposition": "TRACK_A_FINALIST_PENDING_CONTROLLER"
            if advancing
            else "NO_CANDIDATE_BEATS_B2_V1",
            "p2_commit": P2_COMMIT,
            "accepted_p2_report_hash": P2_HASH,
            "dataset_manifest_hash": experiment.dataset_hash,
            "split_id": experiment.plan.split_id,
            "full_archive_manifest_sha256": manifest["manifest_sha256"],
            "holdout_status": "SEALED_UNTOUCHED",
            "anchor_bit_identical": experiment.anchor_hashes,
            "trials": experiment.trials,
            "integrity_checks": integrity,
            "skipped_conditional_trials": skipped,
            "conditional_selection": selection,
            "pre_neighbor_gates": {
                k: {str(g): v for g, v in rows.items()} for k, rows in before.items()
            },
            "gates": {k: {str(g): v for g, v in rows.items()} for k, rows in final_gates.items()},
            "selected_for_neighbors": finalist,
            "robustness_slots": list(robust),
            "advancing_track_a_slot": advancing,
            "budget": experiment.registry.p3_budget(experiment.dataset_hash),
            "statistics": {
                "trade_bootstrap": "NULL_CENTERED_FIXED_LENGTH_CIRCULAR_BLOCK_5_TRADES",
                "portfolio_sensitivity": "NULL_CENTERED_FIXED_LENGTH_CIRCULAR_BLOCK_5_SCORED_UTC_DAYS",
                "bootstrap_seed": 20261125,
                "bootstrap_resamples": 2000,
                "dsr": "Unannualized daily Sharpe, population sample skewness and non-excess kurtosis, and observed cross-trial Sharpe dispersion. M counts completed non-anchor specs. Correlated trials and small samples limit inference.",
                "drawdown": "REALIZED_CASHFLOW_EQUAL_1R",
            },
        }
    )
    report = {**body, "report_hash": digest(body)}
    from .render import markdown

    rendered = markdown(report)
    write_output(root / "p3_track_a_report.json", pretty_json(report))
    write_output(root / "p3_track_a_report.md", rendered)
    return {
        "report_hash": report["report_hash"],
        "disposition": report["disposition"],
        "budget": report["budget"],
    }
