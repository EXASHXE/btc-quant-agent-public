"""Single-use local DEV entrypoints. An exact external Owner receipt is mandatory."""

import argparse
import hashlib
import json
import subprocess
from dataclasses import fields, is_dataclass
from decimal import Decimal
from itertools import groupby, pairwise, product
from pathlib import Path
from types import MappingProxyType

from .._common import MINUTE, ResearchError
from . import oi_dev as d
from . import s2_bar_studies as a
from . import s2_learned_dev as b
from . import s2_report as report
from . import s2_sol_dev as e
from .s2_sources import AB, CORE, END, INVENTORY, PINS, ROOT, check, qualify

EVIDENCE = ROOT.parents[1] / "evidence"
VARIANTS = dict(zip(("A-ETH", "A-ETH-LOSS", "A-BTC"), a.STUDY_VARIANT_CATALOG, strict=True))
KEYS = (*VARIANTS, "B", "D", "E")
BRANCH = "feat/r22-s2-integrated-dev-ready"
ORDERS = ("PROTECTIVE_FIRST", "FUNDING_FIRST")
D_PATHS = tuple(
    d.life.EvalPath(lag * MINUTE, cost, order)
    for lag, cost, order in product((5, 10, 15), ("BASE", "ADVERSE"), ORDERS)
)
HALVES = (
    1640995200000,
    1656633600000,
    1672531200000,
    1688169600000,
    1704067200000,
    1719792000000,
    1735689600000,
    1751328000000,
    1767225600000,
    END,
)


def encode(value):
    if isinstance(value, Decimal) and value.is_finite():
        return str(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, MappingProxyType):
        return dict(value)
    if is_dataclass(value):
        return {f.name: getattr(value, f.name) for f in fields(value)}
    raise TypeError(type(value).__name__)


def canonical(obj):
    return (
        json.dumps(obj, sort_keys=True, allow_nan=False, indent=2, default=encode) + "\n"
    ).encode()


def checkout():
    repo = Path(__file__).resolve().parents[5]

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    if git("branch", "--show-current") != BRANCH or git(
        "status", "--porcelain", "--untracked-files=all"
    ):
        raise ResearchError("Grant requires clean integrated branch")
    return {
        "branch": BRANCH,
        "commit": git("rev-parse", "HEAD"),
        "tree": git("rev-parse", "HEAD^{tree}"),
    }


def bar_configs(key, run):
    variant = a.STUDY_VARIANT_CATALOG[VARIANTS[key]]
    for start, end in pairwise(HALVES):
        for order in ("LOW_THEN_HIGH", "HIGH_THEN_LOW"):
            config = {
                "grant_id": run,
                "run_id": f"{run}-{start}-{order}",
                "study_id": variant.study_id,
                "candidate_id": variant.candidate_id,
                "control_id": variant.control_id,
                "instrument": variant.instrument,
                "frame": "5m",
                "eval_start_ms": start,
                "eval_end_ms": end,
                "leading_bars": 288,
                "data03_manifest_path": str(ROOT / INVENTORY),
                "expected_data03_manifest_sha256": PINS[INVENTORY],
                "activation_latency_ms_list": [1000, 300000],
                "cost_scenario_names": ["BASE_PROXY", "ADVERSE_PROXY"],
                "funding_scenarios": list(ORDERS),
                "bar_execution_mode": "NEXT_OPEN_OR_CLOSE",
                "capacity_budget_mode": "SHARED_CONSERVATIVE_BAR_BUDGET",
                "intrabar_probe_order": order,
                "eth_exit_variant": variant.eth_exit_variant,
                "dev_trial_count_increment": 1,
                "initial_cash": "10000",
                "term_basis": "PROXY_ASSUMPTION",
                "cutoff_ms": END,
                "expected_implementation_sha256": a.current_implementation_sha256(),
            }
            config["expected_contract_sha256"] = a.compute_grant_contract_sha256(config)
            a.parse_dev_grant_json(config)
            yield config


def proposal(key):
    check(key in KEYS, "study key")
    run = f"R22-INT-{key}-DEV-01"
    if key in VARIANTS:
        configs = list(bar_configs(key, run))
        assets = [configs[0]["instrument"]]
        plan = {
            "independent_half_year_accounts": True,
            "blocks": configs,
            "compulsory_cells": 8 * len(configs),
            "config": a.STUDY_VARIANT_CATALOG[VARIANTS[key]].config,
        }
    elif key == "B":
        assets = AB
        plan = {
            "model": b.contract(),
            "compulsory_cells": 24,
            "conditional_censoring_limit": 24,
            "protective": "full adverse fill plus lagged volume shortfall diagnostic",
        }
    elif key == "D":
        assets = CORE
        plan = {
            "calendar": d.DEV_CALENDAR,
            "policies": d.POLICIES,
            "config": d.DEFAULT_POLICY_CONFIG,
            "block_ms": d.BLOCK,
            "paths": D_PATHS,
            "compulsory_cells": 36,
            "entries": "bar grid only",
        }
    else:
        assets = ["SOLUSDT"]
        plan = {
            "calendar": [e.BEGIN, END],
            "policies": e.ARMS,
            "paths": e.PATHS,
            "costs": [e.BASE, e.STRESS],
            "window": e.WINDOW,
            "compulsory_cells": 16,
            "paired_flat": True,
        }
    return {
        "status": "NOT ISSUED",
        "authority": "Owner",
        "run": run,
        "assets": assets,
        "code": checkout(),
        "plan": plan,
        "manifest_pins": PINS,
        "terms": "PROXY_ASSUMPTION",
        "history": {"start": 1638316800000, "end_exclusive": END, "december_2021": "leading only"},
        "resource": "R5 Ordinary, serial, 1 numerical thread",
        "report": "results.jsonl",
        "initial_usdt": 10000,
        "max_attempts": 1,
        "choices": len(assets),
        "accounting": {"M_global": 34, "M_2_0": 1, "WP4": 313, "append": False},
        "output": str(EVIDENCE / run),
        "schema": report.SCHEMA,
    }


def reserve(template):
    """Canonical byte match is an interlock. Controller verifies Owner provenance externally."""
    output = EVIDENCE / template["run"]
    grant = EVIDENCE / (template["run"] + ".ISSUED.json")
    expected = canonical(template | {"status": "ISSUED"})
    if grant.is_symlink() or not grant.is_file() or grant.read_bytes() != expected:
        raise ResearchError("NOT ISSUED or mismatched grant")
    output.mkdir(mode=0o700, exist_ok=False)
    (output / "grant.json").write_bytes(expected)
    return output


def evaluate(key, plan, audit, emit):
    if key in VARIANTS:
        for raw in plan["blocks"]:
            grant = a.parse_dev_grant_json(raw)
            emit("attempt", grant.run_id)
            suite = a.run_dev_granted_study(grant, allow_dev_outcome_run=True)
            expected = set(
                product(
                    raw["cost_scenario_names"],
                    raw["funding_scenarios"],
                    raw["activation_latency_ms_list"],
                )
            )
            actual = {
                (
                    r.candidate.account.cost_scenario,
                    r.candidate.account.scenario,
                    r.candidate.account.latency_activation_ms,
                )
                for r in suite.scenarios
            }
            check(
                expected == actual
                and len(expected) == len(suite.scenarios)
                and suite.intrabar_probe_order == raw["intrabar_probe_order"],
                "A scenario drift",
            )
            emit("paired", suite)
            for _, group in groupby(report.bar_reports(suite), key=lambda row: row["scenario"]):
                yield list(group)
    elif key == "B":
        catalog = b.Catalog(ROOT)
        for asset, path in product(AB, b.PATHS):
            for missing in (None, -2.0):
                emit("attempt", [asset, path, missing])
                source = b.DevSource(catalog, asset, path)
                result = b.evaluate(
                    source, asset, path, b.DEV_CALENDAR, missing_r=missing, emit=emit
                )
                result["lineage"] = source.lineage
                books = list(report.learned_reports(result))
                del result["rows"]
                emit("learned", result)
                yield books
                excluded = bool(result["excluded"])
                del result, source
                if not excluded:
                    break
    elif key == "D":
        for asset, path in product(CORE, D_PATHS):
            clocks = audit["coverage"][asset + "/perp/funding/settlement"]["clocks"]
            rows = []
            for policy in d.POLICIES:
                emit("attempt", [asset, path, policy])
                result = d.account(d.DevTapeSource(), asset, path, policy, clocks, emit)
                emit("oi", result)
                rows.append(report.oi_report(asset, policy, path, result, d.DEV_CALENDAR))
            yield rows
    else:
        from .s2_sol_data import partitions

        files = partitions()
        for coverage in audit["coverage"].values():
            check(
                all(stop <= e.BEGIN for _, stop in coverage.get("gaps", [])), "SOL post-gap clocks"
            )
        rows = []
        missed = set()
        for row in e.study(lambda: e.calendar(files)):
            if row[0] == "flat":
                # Keep common-origin counterfactuals separate from compounded NAV.
                t = row[4]
                totals = rows[-1]["common_origins"]
                for group in ("all", "failed" if row[6] else "accepted"):
                    totals[group + "_count"] += 1
                    totals[group + "_net"] += row[8]
                if t in missed:
                    totals["missed_count"] += 1
                    totals["missed_alternative_net"] += row[8]
                    emit("missed", [*row[1:5], 0, row[8]])
            emit(row[0], row)
            if row[0] == "account":
                if len(rows) == len(e.ARMS):
                    yield rows
                    rows = []
                rows.append(report.sol_report(row, e.BEGIN, END))
                rows[-1]["common_origins"] = {
                    k: 0
                    for k in (
                        "all_count",
                        "all_net",
                        "failed_count",
                        "failed_net",
                        "accepted_count",
                        "accepted_net",
                        "missed_count",
                        "missed_alternative_net",
                    )
                }
                missed = set()
                for t, event, *_ in row[4]["log"]:
                    if event == "probe":
                        origin = t
                        missed.add(t)
                    elif event == "open":
                        missed.discard(origin)
        yield rows


def launch(key):
    template = proposal(key)
    out = reserve(template)
    with (out / "results.jsonl").open("x") as stream:

        def emit(kind, value):
            json.dump(
                {"kind": kind, "mode": "DEV", "run": template["run"], "data": value},
                stream,
                default=encode,
                allow_nan=False,
                separators=(",", ":"),
            )
            stream.write("\n")
            if kind in ("attempt", "complete", "failure", "comparison"):
                stream.flush()

        try:
            audit = qualify(key[0], template["assets"])
            emit("sources", audit)
            baseline = {}
            cells = 0
            seen = set()
            for rows in evaluate(key, template["plan"], audit, emit):
                for row in rows:
                    identity = canonical(
                        [
                            row["asset"],
                            row["scenario"],
                            row["policy"],
                            row["start_ms"],
                            row["end_exclusive_ms"],
                        ]
                    )
                    check(identity not in seen, "duplicate account cell")
                    seen.add(identity)
                    emit("account_summary", row)
                pair = report.comparison(rows)
                clock = (pair["asset"], pair["start"], pair["end"])
                reference = baseline.setdefault(clock, pair["ranks"])
                pair["rank_changed_vs_primary"] = (
                    pair["ranks"] != reference if reference and pair["ranks"] else None
                )
                emit("comparison", pair)
                cells += len(rows) if key == "E" else 1
            limit = template["plan"]["compulsory_cells"]
            check(
                limit <= cells <= limit + template["plan"].get("conditional_censoring_limit", 0),
                "incomplete scenario matrix",
            )
            check(checkout() == template["code"], "checkout drift")
            emit(
                "complete",
                {
                    "cells": cells,
                    "contract_sha256": hashlib.sha256(canonical(template)).hexdigest(),
                },
            )
        except Exception as exc:
            emit("failure", str(exc))
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("action", choices=("proposal", "run"))
    parser.add_argument("key", choices=KEYS)
    args = parser.parse_args()
    if args.action == "proposal":
        print(canonical(proposal(args.key)).decode(), end="")
    else:
        launch(args.key)
