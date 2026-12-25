"""ETH expanding study over supplied projections only. No historical reader or grant."""

import gc
import json
import multiprocessing
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import asdict, replace
from decimal import Decimal
from typing import NamedTuple

from .._common import DAY, ZERO, D, ResearchError, digest, exact
from . import s2_h3_report as report
from . import s2_h12_perf as perf
from . import s2_h12_replay as replay
from .market import DEV_CUTOFF_MS, DEV_START_MS
from .replay_adapter import BarReplayBundle, evaluate_replay
from .s2_bar_studies import DEFAULT_INITIAL_CASH, ETH_RECOVERY_STUDY_SPEC, make_eth_recovery_policy
from .s2_h3_contracts import FOLDS, H3, LIMITS, SEED, Pins, describe, inject, scenarios
from .s2_h12_model import ACTIONS, REFERENCE, fit, select
from .s2_h12_states import BAR, Episode, population

OOS = FOLDS[0]
MAX_ACCOUNT_WORKERS = 4
LabelBuilder = Callable[[BarReplayBundle, tuple[Episode, ...], replay.Path], Iterable[replay.Label]]
ORIGINALS = {"A_SPOT": "SPOT_CONFIRM_24H", "A_PERP": REFERENCE}
_ORIGINAL_REPLAY_ACCOUNT = replay.account


class CacheKey(NamedTuple):
    code_head: str
    data_manifest_sha256: str
    projection_pin: str
    scenario_id: str
    plan_catalog_digest: str
    config_digest: str


def cached_labels(cache, key, bundle, episodes, path, label_builder: LabelBuilder, catalog=H3):
    """Never publish incomplete batches. Validate cached origins on reuse, too."""
    plan_ids = {p.plan_id for p in catalog.plans}
    if key.plan_catalog_digest != catalog.digest or key.scenario_id != path.scenario_id:
        raise ResearchError("Cache key does not bind catalog and path")
    hit = key in cache
    rows = cache[key] if hit else tuple(label_builder(bundle, episodes, path))
    expected = {e.episode_id: e for e in episodes if e.state is not None}
    for r in rows:
        origin = expected.pop(r.state.episode_id, None)
        if (
            origin is None
            or origin.state != r.state
            or type(r.outcomes) is not tuple
            or len(r.outcomes) != len(plan_ids)
            or {v.plan_id for v in r.outcomes} != plan_ids
            or any(
                v.scenario_id != key.scenario_id
                or v.expiry_ms != origin.expiry_ms
                or v.budget != DEFAULT_INITIAL_CASH * path.config.risk_fraction
                or (v.unsupported_reason and (v.net_usdt is not None or v.net_r is not None))
                or (
                    not v.unsupported_reason
                    and (v.net_usdt is None or v.net_r is None or v.maturity_ms is None)
                )
                for v in r.outcomes
            )
            or (
                not r.exclusion
                and (
                    r.max_maturity_ms is None
                    or (catalog == H3 and r.max_maturity_ms != path.bound(origin))
                    or any(
                        v.maturity_ms is None
                        or not r.state.decision_ms <= v.maturity_ms <= r.max_maturity_ms
                        or v.maturity_ms >= DEV_CUTOFF_MS
                        for v in r.outcomes
                    )
                )
            )
        ):
            raise ResearchError("Unpaired, stale or invalid H3 labels")
    if expected:
        raise ResearchError("Missing H3 origins")
    if not hit:
        rows = tuple(sorted(rows, key=lambda r: (r.state.decision_ms, r.state.episode_id)))
        cache[key] = rows
    return rows, hit


def _project(bundle, path):
    if (
        bundle.instrument != "ETHUSDT"
        or bundle.frame != "5m"
        or bundle.frame_ms != BAR
        or bundle.observation_lag_ms != path.lag_ms
        or bundle.bar_execution_mode != path.mode
        or bundle.intrabar_probe_order != path.probes
        or not bundle.records
        or bundle.records[0].time_ms > DEV_START_MS + BAR
        or bundle.records[-1].time_ms < DEV_CUTOFF_MS - BAR - 1
        or bundle.eval_end_ms != DEV_CUTOFF_MS
        or not bundle.records[-1].terminal
        or any(
            not DEV_START_MS <= r.time_ms <= r.available_ms < DEV_CUTOFF_MS for r in bundle.records
        )
        or any(not DEV_START_MS <= t < DEV_CUTOFF_MS for t in bundle.funding_times)
    ):
        raise ResearchError("Invalid ETH DEV projection or cutoff")

    def bars():
        for key in bundle.decision_sources:
            b = bundle.context_by_source[key]
            if b.open_ms < DEV_START_MS or (
                b.available_ms >= SEED and (b.is_warmup or not b.in_eval_window)
            ):
                raise ResearchError("Projection must include 2022 training decisions")
            yield replace(b, is_warmup=True) if b.available_ms < SEED else b

    episodes = tuple(population(bars(), path.config))
    start = bisect_left(bundle.records, OOS, key=lambda r: r.time_ms)
    oos = replace(
        bundle,
        records=bundle.records[start:],
        eval_start_ms=OOS,
        decision_sources=tuple(
            k for k in bundle.decision_sources if bundle.context_by_source[k].available_ms >= OOS
        ),
        funding_times=tuple(t for t in bundle.funding_times if t >= OOS),
    )
    # A must form its own blocks on the same leading history without trading in it.
    contexts = {
        k: replace(b, is_warmup=True) if b.available_ms < OOS else b
        for k, b in bundle.context_by_source.items()
    }
    original = replace(bundle, eval_start_ms=OOS, context_by_source=contexts)
    return episodes, oos, original


def _policies(rows, scenario, limits, external):
    extensions = ()
    if external is not None and rows:
        # Join only after labeling. The cached states and labels remain unchanged.
        rows = tuple(replace(r, state=inject(r.state, *external(r.state))) for r in rows)
        extensions = tuple(sorted(k for k in rows[0].state.features if "." in k))
        if any(r.state.features.keys() != rows[0].state.features.keys() for r in rows):
            raise ResearchError("Changing extension schema")
    forecasts, folds = {}, []
    choices = {
        k: {}
        for k in ("CASH", *ACTIONS, "FILTER", "FIXED_PEER", "JOINT_SELECTOR", "ACTIVITY_MATCHED")
    }
    for start, end in zip(FOLDS, (*FOLDS[1:], DEV_CUTOFF_MS), strict=True):
        model = fit(rows, start, scenario, extensions=extensions)
        ids = []
        for r in rows:
            s = r.state
            if not start <= s.decision_ms < end:
                continue
            k = s.episode_id
            ids.append(k)
            f = forecasts[k] = model.predict(s, scenario)
            choices["CASH"][k] = "FLAT"
            for a in ACTIONS:
                choices[a][k] = a
            choices["FILTER"][k] = select(f, limits, (REFERENCE,))
            choices["FIXED_PEER"][k] = model.fixed_peer
            choices["JOINT_SELECTOR"][k] = select(f, limits)
        # Ex post timing diagnostic only. Preserve each fold's entire plan histogram.
        for k, other in zip(
            ids, sorted(ids, key=lambda x: digest(["H3-match-v1", x])), strict=True
        ):
            choices["ACTIVITY_MATCHED"][k] = choices["JOINT_SELECTOR"][other]
        folds.append(
            {
                "asof": start,
                "end_exclusive": end,
                "train": len(model.weights),
                "moves": model.groups,
                "last_maturity": model.last_maturity,
                "peer": model.fixed_peer,
                "features": model.names,
                "excluded": dict(Counter(model.excluded.values())),
                "oos": len(ids),
            }
        )
    return choices, forecasts, folds


def _turnover(step):
    return sum((abs(p.delta) * p.price for p in step.postings if p.delta), ZERO)


def _account(bundle, episodes, path, name, choices, *, oos_index=None, use_fast_replay=True):
    turnover = ZERO

    def observe(step):
        nonlocal turnover
        turnover += _turnover(step)

    def choose(state, _):
        return choices[state.episode_id]

    if use_fast_replay and replay.account is _ORIGINAL_REPLAY_ACCOUNT:
        acc = perf.account_fast(
            bundle,
            episodes,
            path,
            choose,
            index=oos_index,
            name=name,
            observe=observe,
        )
    else:
        acc = replay.account(
            bundle,
            episodes,
            path,
            choose,
            name=name,
            observe=observe,
        )
    unknown = sum(bool(v.unsupported_reason) for v in acc.outcomes.values())
    # Keep actual observation bounds distinct from the declared OOS calendar.
    row = acc.report
    row.update(
        first_event_ms=row["start_ms"],
        last_event_ms=row["end_exclusive_ms"] - 1,
        start_ms=OOS,
        end_exclusive_ms=DEV_CUTOFF_MS,
        unsupported_basis="account decisions",
    )
    days = D(DEV_CUTOFF_MS - OOS) / DAY
    row["annualized"] = (
        (row["final_nav"] / row["initial_nav"]) ** (D(365) / days) - 1
        if row["final_nav"] and row["final_nav"] > 0
        else None
    )
    if row["fills_per_day"] is not None:
        row["fills_per_day"] = row["trade_stats"]["fills"] / days
    return report.economics(row, turnover, unknown, len(acc.choices))


_FORK_ACC_BUNDLE: BarReplayBundle | None = None
_FORK_ACC_INDEX: perf.TapeIndex | None = None
_FORK_ACC_DECISIONS: tuple[Episode, ...] = ()
_FORK_ACC_PATH: replay.Path | None = None
_FORK_ACC_CHOICES: dict[str, dict[str, str]] = {}
_FORK_ACC_FAST: bool = True


def _run_account_worker(name: str):
    assert _FORK_ACC_BUNDLE is not None and _FORK_ACC_PATH is not None
    return name, _account(
        _FORK_ACC_BUNDLE,
        _FORK_ACC_DECISIONS,
        _FORK_ACC_PATH,
        name,
        _FORK_ACC_CHOICES[name],
        oos_index=_FORK_ACC_INDEX,
        use_fast_replay=_FORK_ACC_FAST,
    )


def _run_h12_accounts(
    oos,
    oos_index,
    decisions,
    path,
    h12_choices: dict[str, dict[str, str]],
    *,
    account_workers: int,
    use_fast_replay: bool,
):
    """Run independent H12 accounts sequentially per account, optionally across <=4 workers."""
    names = tuple(h12_choices)
    if account_workers == 1 or len(names) <= 1 or replay.account is not _ORIGINAL_REPLAY_ACCOUNT:
        return {
            name: _account(
                oos,
                decisions,
                path,
                name,
                h12_choices[name],
                oos_index=oos_index,
                use_fast_replay=use_fast_replay,
            )
            for name in names
        }

    eff_workers = min(account_workers, MAX_ACCOUNT_WORKERS, len(names))
    global _FORK_ACC_BUNDLE, _FORK_ACC_INDEX, _FORK_ACC_DECISIONS
    global _FORK_ACC_PATH, _FORK_ACC_CHOICES, _FORK_ACC_FAST
    _FORK_ACC_BUNDLE = oos
    _FORK_ACC_INDEX = oos_index
    _FORK_ACC_DECISIONS = decisions
    _FORK_ACC_PATH = path
    _FORK_ACC_CHOICES = h12_choices
    _FORK_ACC_FAST = use_fast_replay
    gc.collect()
    gc.freeze()
    pool = None
    try:
        ctx = multiprocessing.get_context("fork")
        pool = ctx.Pool(processes=eff_workers, initializer=perf._worker_init_single_thread)
        results_by_name = dict(pool.imap_unordered(_run_account_worker, names, chunksize=1))
        pool.close()
        pool.join()
        pool = None
    except BaseException:
        if pool is not None:
            pool.terminate()
            pool.join()
        raise
    finally:
        gc.unfreeze()
        _FORK_ACC_BUNDLE = None
        _FORK_ACC_INDEX = None
        _FORK_ACC_DECISIONS = ()
        _FORK_ACC_PATH = None
        _FORK_ACC_CHOICES = {}
        _FORK_ACC_FAST = True
    return {name: results_by_name[name] for name in names}


def _original(bundle, path, name):
    factory = make_eth_recovery_policy(
        replace(path.config, require_spot_acceptance=name == "A_SPOT"),
        terms=path.terms,
        cost_spec=path.cost,
        policy_id=name,
        order_filter_schedule=path.filters,
    )
    evaluation = evaluate_replay(
        bundle,
        factory,
        study_id=ETH_RECOVERY_STUDY_SPEC.study_id,
        policy_id=name,
        initial_cash=DEFAULT_INITIAL_CASH,
        terms=path.terms,
        cost_spec=path.cost,
        scenario=path.priority,
    )
    a = evaluation.account
    unknown = a.mark_gap_exposure_unresolved or a.capacity_overflow_unresolved
    daily = {}
    turnover = ZERO
    for step in evaluation.steps:
        if step.record.time_ms >= OOS:
            daily[step.record.time_ms // DAY] = step.state.nav
            turnover += _turnover(step)
    nav = peak = DEFAULT_INITIAL_CASH
    curve = []
    longest = span = 0
    if not unknown:
        for day in range(OOS // DAY, DEV_CUTOFF_MS // DAY):
            nav = daily.get(day, nav)
            curve.append([day, nav])
            peak = max(peak, nav)
            span = span + 1 if nav < peak else 0
            longest = max(longest, span)
    result = {
        "policy": name,
        "scenario": path.scenario_id,
        "start_ms": OOS,
        "end_exclusive_ms": DEV_CUTOFF_MS,
        "initial_nav": a.initial_cash,
        "final_nav": None if unknown else a.final_nav,
        "net_return": None if unknown else a.compounded_return,
        "daily_nav": curve,
        "max_drawdown": None if unknown else a.max_intraday_drawdown,
        "underwater_days": None if unknown else longest,
        "unrecovered": None if unknown else bool(span),
        "fees": a.fee_cost,
        "impact": a.spread_proxy_cost + a.slippage_cost + a.forced_gap_cost,
        "funding": a.funding_pnl,
        "capital_usdt_ms": a.capital_time_usdt_days * DAY,
        "peak_risk": a.max_peak_risk,
        "unsupported": "MARK_GAP_OR_CAPACITY" if unknown else None,
        "counts": dict(Counter(e.disposition for e in evaluation.episodes)),
        "unsupported_basis": "whole account",
        "equivalence": {
            "compared_to": ORIGINALS[name],
            "deduplicated": False,
            "reason": "A tracks a single active setup and lacks H12 entry TTL and partial-entry cancellation.",
        },
    }
    return report.economics(result, turnover, int(unknown), 1)


@exact
def _scenario(
    projection,
    rows,
    path,
    limits,
    external,
    *,
    oos_index=None,
    account_workers=1,
    use_fast_replay=True,
):
    episodes, oos, original = projection
    decisions = tuple(e for e in episodes if e.state and e.state.decision_ms >= OOS)
    choices, forecasts, folds = _policies(rows, path.scenario_id, limits, external)
    test = tuple(r for r in rows if r.state.decision_ms >= OOS)
    joint = choices["JOINT_SELECTOR"]
    h12_choices = {name: actions for name, actions in choices.items() if name != "ACTIVITY_MATCHED"}
    accounts = _run_h12_accounts(
        oos,
        oos_index,
        decisions,
        path,
        h12_choices,
        account_workers=account_workers,
        use_fast_replay=use_fast_replay,
    )
    for name in ORIGINALS:
        accounts[name] = _original(original, path, name)
    return dict(
        **describe(path),
        ttl_bars=path.ttl_bars,
        residual_bars=path.residual_bars,
        label_exclusions=dict(Counter(r.exclusion for r in test if r.exclusion)),
        folds=folds,
        activity_match="L2 only. Ex post within-fold hash permutation of joint actions. Exact intended activity and plan mix, realized fills may differ.",
        choices={k: dict(Counter(v.values())) for k, v in choices.items()},
        oracle=report.oracle(test),
        L1=report.calibration(test, forecasts),
        L2={k: report.lift(test, joint, v) for k, v in choices.items() if k != "JOINT_SELECTOR"},
        L3={"accounts": accounts, "joint_growth_minus": report.growth(accounts)},
    )


_ORIGINAL_SCENARIO = _scenario


def run_study(
    bundles: Callable[[str], BarReplayBundle],
    pins: Pins,
    *,
    paths=None,
    catalog=H3,
    limits=LIMITS,
    cache=None,
    label_builder: LabelBuilder | None = None,
    external=None,
    enable_external=False,
    label_workers: int = 1,
    account_workers: int = 1,
    use_fast_replay: bool = True,
):
    """Build each probe tape once. Caller pins bind the exact source and tape construction.

    By default (``use_fast_replay=True`` and ``label_builder is None``), uses grouped
    ``s2_h12_perf.labels_for_scenarios`` with a shared ``TapeIndex`` per probe bundle,
    and executes continuous OOS H12 accounts via ``account_fast`` (strictly sequential
    per account, optionally parallelized across up to ``MAX_ACCOUNT_WORKERS=4``
    independent accounts).

    The optional external callback receives only State and returns (plain mapping, clock).
    Enabling it identifies a separate ablation, never the primary H3 comparison.
    """
    catalog.require_h3()
    if type(label_workers) is not int or label_workers < 1:
        raise ResearchError("label_workers must be a positive integer")
    if type(account_workers) is not int or not 1 <= account_workers <= MAX_ACCOUNT_WORKERS:
        raise ResearchError(f"account_workers must be an integer in 1..{MAX_ACCOUNT_WORKERS}")
    paths = tuple(scenarios() if paths is None else paths)
    if not paths:
        raise ResearchError("Empty study")
    first = paths[0]
    allowed = scenarios(first.config, ttl_bars=first.ttl_bars, residual_bars=first.residual_bars)
    if (
        any(p not in allowed for p in paths)
        or len({p.scenario_id for p in paths}) != len(paths)
        or (enable_external and external is None)
    ):
        raise ResearchError("Invalid H3 study configuration")
    config_digest = digest(
        {
            "seed": SEED,
            "folds": FOLDS,
            "end": DEV_CUTOFF_MS,
            "limits": [str(limits.loss_usdt), str(limits.capital_hours)],
            "initial": DEFAULT_INITIAL_CASH,
            "config": first.config,
            "ttl_bars": first.ttl_bars,
            "residual_bars": first.residual_bars,
            "external": enable_external,
        }
    )
    results = []
    oos_index_cache: dict[int, perf.TapeIndex] = {}
    for path, projection, key, rows, hit in scenario_batches(
        bundles,
        pins,
        paths,
        catalog,
        config_digest,
        cache,
        label_builder,
        label_workers=label_workers,
        use_fast_replay=use_fast_replay,
    ):
        oos = projection[1]
        oos_index = None
        if use_fast_replay and replay.account is _ORIGINAL_REPLAY_ACCOUNT:
            oid = id(oos)
            if oid not in oos_index_cache:
                oos_index_cache.clear()
                oos_index_cache[oid] = perf.prepare_tape_index(oos)
            oos_index = oos_index_cache[oid]
        if _scenario is _ORIGINAL_SCENARIO:
            result = _scenario(
                projection,
                rows,
                path,
                limits,
                external if enable_external else None,
                oos_index=oos_index,
                account_workers=account_workers,
                use_fast_replay=use_fast_replay,
            )
        else:
            result = _scenario(
                projection,
                rows,
                path,
                limits,
                external if enable_external else None,
            )
        result.update(cache_hit=hit, cache_key=key._asdict())
        results.append(result)
        common = projection[0]
        del projection
    oos_index_cache.clear()
    return {
        "study": "H5_ABLATION" if enable_external else "H3",
        "pins": asdict(pins),
        "config_digest": config_digest,
        "catalog_digest": catalog.digest,
        "limits": asdict(limits),
        "population": {
            "resolutions": dict(Counter(e.resolution for e in common)),
            "decisions": sum(e.state is not None for e in common),
            "missing_spot": sum(e.spot_missing for e in common),
        },
        "scenarios": results,
        "ranking_reversals": report.reversals(results),
    }


def scenario_batches(
    bundles,
    pins,
    paths,
    catalog,
    config_digest,
    cache,
    label_builder=None,
    *,
    label_workers: int = 1,
    use_fast_replay: bool = True,
):
    """Common population and cache seam. H4 supplies catalog-aware labels and analysis."""
    common = None
    use_grouped_perf = label_builder is None and use_fast_replay and catalog == H3
    fallback_builder = replay.labels if label_builder is None else label_builder
    for probes in dict.fromkeys(p.probes for p in paths):
        bundle = bundles(probes)
        group = [p for p in paths if p.probes == probes]
        projection = _project(bundle, group[0])
        episodes = projection[0]
        if common is not None and episodes != common:
            raise ResearchError("Scenario-dependent population")
        common = episodes
        keys_by_scen = {
            path.scenario_id: CacheKey(
                pins.code_head,
                pins.data_manifest_sha256,
                pins.projection_pin,
                path.scenario_id,
                catalog.digest,
                config_digest,
            )
            for path in group
        }
        batched_labels: dict[str, tuple[replay.Label, ...]] | None = None
        if use_grouped_perf:
            missed_paths = [
                path
                for path in group
                if cache is None or keys_by_scen[path.scenario_id] not in cache
            ]
            if missed_paths:
                full_index = perf.prepare_tape_index(bundle)
                batched_labels = perf.labels_for_scenarios(
                    {probes: bundle},
                    episodes,
                    missed_paths,
                    indexes_by_probe={probes: full_index},
                    workers=label_workers,
                )
                del full_index
        for path in group:
            key = keys_by_scen[path.scenario_id]
            if batched_labels is not None and path.scenario_id in batched_labels:

                def builder(_b, _e, p, _m=batched_labels):
                    return _m[p.scenario_id]
            else:
                builder = fallback_builder
            # With no caller-owned cache, release each batch after its four fits.
            rows, hit = cached_labels(
                {} if cache is None else cache, key, bundle, episodes, path, builder, catalog
            )
            yield path, projection, key, rows, hit
        del batched_labels, projection, bundle


def serialize(result):
    def money(value):
        if not isinstance(value, Decimal):
            raise TypeError(type(value))
        return str(value)

    return json.dumps(result, default=money, sort_keys=True, allow_nan=False, separators=(",", ":"))
