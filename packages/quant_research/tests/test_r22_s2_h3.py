"""Invented bars on sparse UTC clocks. No historical store or grant."""

import json
from dataclasses import replace

import pytest
from quant_research._common import DAY, ZERO, D, ResearchError
from quant_research.r22 import s2_h3_report as report
from quant_research.r22 import s2_h3_study as study
from quant_research.r22.lifecycle import Observation, Record
from quant_research.r22.market import DEV_CUTOFF_MS, DEV_START_MS
from quant_research.r22.replay_adapter import BarObservationContext, BarReplayBundle
from quant_research.r22.s2_bar_studies import EthRecoveryConfig
from quant_research.r22.s2_h3_contracts import (
    FOLDS,
    H3,
    SEED,
    Pins,
    PlanCatalog,
    describe,
    inject,
    scenarios,
)
from quant_research.r22.s2_h12_model import ACTIONS, REFERENCE, Limits
from quant_research.r22.s2_h12_replay import Plan, labels
from quant_research.r22.s2_h12_states import BAR

CFG = EthRecoveryConfig(
    macro_bars=2,
    macro_lookback=1,
    pullback_bars=1,
    atr_blocks=1,
    accept_bars=1,
    setup_expiry_bars=3,
)
PATHS = scenarios(CFG)
PINS = Pins("a" * 40, "b" * 64, "c" * 64)


def tape(probes):
    # Separate independent recoveries and a decision just before every refit.
    starts = [DEV_START_MS + BAR, SEED + DAY, SEED + 3 * DAY]
    for t in FOLDS:
        starts.extend((t - 5 * BAR, t + 3 * DAY, t + 6 * DAY))
    starts.append(DEV_CUTOFF_MS - 6 * BAR)
    records, contexts, indices, budgets = [], {}, {}, {}
    for j, start in enumerate(starts):
        bars = [
            (100, 110),
            (110, 108),
            (109, 108),
            (108, 112),
            (112, 113),
            (113, 140),
            (140, 142),
            (142, 142),
        ]
        if j % 3 == 1:
            bars[5:] = [(113, 100), (100, 100), (100, 100)]
        for i, (opening, close) in enumerate(bars):
            t = start + i * BAR
            if t >= DEV_CUTOFF_MS - BAR:
                break
            k = str(t)
            idx = len(contexts)
            op, px = D(opening), D(close)
            spot = None if i == 3 else D(120 if i >= 4 else 100)
            b = BarObservationContext(
                "ETHUSDT",
                "5m",
                BAR,
                idx,
                t - BAR,
                t,
                t,
                True,
                False,
                i == 0,
                op,
                max(op, px),
                min(op, px),
                px,
                D(500),
                px * 500,
                op,
                max(op, px),
                min(op, px),
                px,
                spot is not None,
                False,
                spot,
                spot,
                spot,
                spot,
                D(10),
                D(1000) if spot else None,
            )
            contexts[k] = b
            budgets[idx] = D(100)
            if i:
                records.append(
                    Record(
                        "ETHUSDT",
                        k + "o",
                        t - BAR + 1000,
                        t - BAR + 1000,
                        Observation(op, op, D(100)),
                        "invented",
                        allow_decision=False,
                    )
                )
                indices[k + "o"] = idx
            records.append(Record("ETHUSDT", k, t, t, Observation(px, px, D(100)), "invented"))
            indices[k] = idx
    end = DEV_CUTOFF_MS - BAR
    indices["end"] = len(contexts)
    budgets[len(contexts)] = D(100)
    records.append(
        Record(
            "ETHUSDT",
            "end",
            end,
            end,
            Observation(D(113), D(113), D(100)),
            "invented",
            terminal=True,
            allow_decision=False,
        )
    )
    return BarReplayBundle(
        "ETHUSDT",
        "5m",
        BAR,
        SEED,
        DEV_CUTOFF_MS,
        "SYNTHETIC",
        "invented",
        tuple(records),
        (),
        contexts,
        tuple(contexts),
        budgets,
        indices,
        (),
        (),
        (),
        (),
        "NEXT_OPEN_OR_CLOSE",
        "SHARED_CONSERVATIVE_BAR_BUDGET",
        probes,
        0,
    )


def test_grid():
    assert len({p.scenario_id for p in PATHS}) == 16
    assert sum(describe(p)["primary"] for p in PATHS) == 1
    assert describe(PATHS[0])["primary"]
    assert {describe(p)["stress"] for p in PATHS} == {
        "BASE",
        "ADVERSE_COST",
        "LATENCY_300S",
        "JOINT_STRESS",
    }
    assert {p.terms.activation_ms for p in PATHS} == {1000, 300000}
    assert {p.priority for p in PATHS} == {"PROTECTIVE_FIRST", "FUNDING_FIRST"}
    assert {p.probes for p in PATHS} == {"LOW_THEN_HIGH", "HIGH_THEN_LOW"}


def test_study(monkeypatch):
    built = []
    observed = []
    calls = []
    actual = study.replay.account

    def counted(bundle, episodes, path, choose, **kw):
        if kw.get("name") == REFERENCE:

            def observe(step):
                if step.record.time_ms == FOLDS[1]:
                    observed.append(step.state.quantity)

            previous = kw["observe"]
            kw["observe"] = lambda s: (observe(s), previous(s))
        return actual(bundle, episodes, path, choose, **kw)

    monkeypatch.setattr(study.replay, "account", counted)

    def build(bundle, episodes, path):
        calls.append(path.scenario_id)
        yield from labels(bundle, episodes, path)

    def bundles(probes):
        built.append(probes)
        return tape(probes)

    cache = {}
    paths = PATHS
    out = study.run_study(bundles, PINS, paths=paths, label_builder=build, cache=cache)
    assert len(built) == 2 and len(cache) == len(calls) == 16
    assert set(calls) == {p.scenario_id for p in paths}
    assert len(observed) == 16 and observed[0] > 0
    assert out["population"]["missing_spot"]
    for run in json.loads(study.serialize(out))["scenarios"]:
        assert not run["cache_hit"]
        assert [f["asof"] for f in run["folds"]] == list(FOLDS)
        assert all(
            f["last_maturity"] < f["asof"] and f["train"] >= 2 and f["oos"] for f in run["folds"]
        )
        assert all(f["excluded"]["PURGED"] > 0 for f in run["folds"])
        assert run["folds"][0]["train"] < run["folds"][-1]["train"]
        assert set(run["L1"]) == set(ACTIONS)
        assert run["L1"][REFERENCE]["brier"] >= 0
        assert run["choices"]["ACTIVITY_MATCHED"] == run["choices"]["JOINT_SELECTOR"]
        assert set(run["choices"]["FILTER"]) <= {"FLAT", REFERENCE}
        assert run["L2"]["FILTER"]["episode_blocks"] > 1
        assert run["L2"]["FIXED_PEER"]["cluster_se_usdt"] is not None
        accounts = run["L3"]["accounts"]
        assert set(accounts) == {
            "CASH",
            *ACTIONS,
            "A_SPOT",
            "A_PERP",
            "JOINT_SELECTOR",
            "FILTER",
            "FIXED_PEER",
        }
        assert accounts["CASH"]["final_nav"] == "10000"
        assert accounts[REFERENCE]["start_ms"] == FOLDS[0]
        assert accounts[REFERENCE]["end_exclusive_ms"] == DEV_CUTOFF_MS
        assert accounts[REFERENCE]["last_event_ms"] < DEV_CUTOFF_MS
        assert accounts[REFERENCE]["daily_es05"] is not None
        assert accounts[REFERENCE]["capital_days"] is not None
        assert all(not k.startswith("h5.") for f in run["folds"] for k in f["features"])
        for name, target in study.ORIGINALS.items():
            eq = accounts[name]["equivalence"]
            assert not eq["deduplicated"] and eq["compared_to"] == target
            assert sum(accounts[name]["counts"].values()) < sum(accounts[target]["counts"].values())
        assert D(accounts[REFERENCE]["turnover_usdt"]) > 0
        assert accounts[REFERENCE]["incremental_break_even_bps"] is not None
        assert accounts[REFERENCE]["counts"]["displaced"] > 0
        assert run["oracle"]["total"] > run["oracle"]["complete"] > 0
    repeat = study.run_study(
        tape,
        PINS,
        paths=paths[:1],
        cache=cache,
        external=lambda s: pytest.fail("disabled extension leaked"),
        label_builder=build,
    )
    again = repeat["scenarios"][0]
    assert again.pop("cache_hit") and len(calls) == 16
    first = out["scenarios"][0]
    first.pop("cache_hit")
    assert again == first


def test_pending_order_crosses_refit(monkeypatch):
    t = FOLDS[1]
    path = PATHS[4]
    b = tape(path.probes)
    b = replace(
        b,
        records=tuple(
            replace(r, value=replace(r.value, capacity=ZERO)) if t - 2 * BAR < r.time_ms <= t else r
            for r in b.records
        ),
    )
    actual = study.replay.account
    snapshots = []

    def watch(bundle, episodes, path, choose, **kwargs):
        if kwargs.get("name") == REFERENCE:
            previous = kwargs["observe"]

            def observe(step):
                previous(step)
                if step.record.time_ms in (t, t + 1000):
                    snapshots.append(step.state)

            kwargs["observe"] = observe
        return actual(bundle, episodes, path, choose, **kwargs)

    monkeypatch.setattr(study.replay, "account", watch)
    study.run_study(lambda _: b, PINS, paths=[path])
    assert snapshots[0].orders and snapshots[1].quantity > 0


def test_cache_changes(monkeypatch):
    cache = {}
    runs = []

    def build(b, episodes, p):
        runs.append(p.scenario_id)
        yield from labels(b, episodes, p)

    monkeypatch.setattr(study, "_scenario", lambda *args: {"L3": {"accounts": {}}})

    def run(pins=PINS, path=PATHS[0], **kw):
        return study.run_study(tape, pins, paths=[path], cache=cache, label_builder=build, **kw)[
            "scenarios"
        ][0]

    assert not run()["cache_hit"]
    assert run()["cache_hit"]
    for k, v in (
        ("code_head", "0" * 40),
        ("projection_pin", "1" * 64),
        ("data_manifest_sha256", "2" * 64),
    ):
        assert not run(replace(PINS, **{k: v}))["cache_hit"]
    assert not run(path=PATHS[2])["cache_hit"]
    assert not run(limits=Limits(120.0, 50000.0))["cache_hit"]
    assert not run(path=replace(PATHS[0], ttl_bars=2))["cache_hit"]
    assert len(cache) == len(runs) == 7
    assert all(isinstance(rows, tuple) and len(k) == 6 for k, rows in cache.items())


def test_bad_projection_or_label_is_never_cached():
    b = tape(PATHS[0].probes)
    cache = {}
    for bad in (
        replace(b, eval_end_ms=DEV_CUTOFF_MS + 1),
        replace(b, funding_times=(DEV_CUTOFF_MS,)),
        replace(b, records=b.records[:-1] + (replace(b.records[-1], available_ms=DEV_CUTOFF_MS),)),
    ):
        with pytest.raises(ResearchError, match="cutoff"):
            study.run_study(lambda _, bad=bad: bad, PINS, paths=PATHS[:1], cache=cache)
    for builder in (lambda *a: (), lambda b, e, p: labels(b, e, PATHS[2])):
        with pytest.raises(ResearchError, match="Missing|Unpaired"):
            study.run_study(tape, PINS, paths=PATHS[:1], label_builder=builder, cache=cache)
    assert not cache


def test_catalog():
    plan = Plan("FAST", "IMMEDIATE", 12, "SHORT_TARGET", "VOL_SIZE")
    extended = PlanCatalog((*H3.plans, plan))
    assert extended.digest != H3.digest == PlanCatalog(tuple(reversed(H3.plans))).digest
    with pytest.raises(ResearchError):
        PlanCatalog((*H3.plans, plan, plan))
    for cat in (
        extended,
        PlanCatalog(
            tuple(replace(p, size="OTHER") if p.plan_id == REFERENCE else p for p in H3.plans)
        ),
    ):
        with pytest.raises(ResearchError, match="five frozen"):
            study.run_study(tape, PINS, catalog=cat)

    def extended_labels(*args):
        for r in labels(*args):
            yield replace(r, outcomes=(*r.outcomes, replace(r.outcomes[1], plan_id="FAST")))

    batch = next(
        study.scenario_batches(tape, PINS, PATHS[:1], extended, "d" * 64, {}, extended_labels)
    )
    assert batch[2].plan_catalog_digest == extended.digest and len(batch[3][0].outcomes) == 6


def test_bridge():
    def extension(s):
        return {"g_t_momentum": None, "g_v_range": None}, None

    cache = {}
    result = study.run_study(
        tape, PINS, paths=PATHS[:1], cache=cache, external=extension, enable_external=True
    )
    assert result["study"] == "H5_ABLATION"
    assert "h5.g_t_momentum" in result["scenarios"][0]["folds"][0]["features"]
    row = next(iter(cache.values()))[0]
    s = row.state
    assert "h5.g_t_momentum" not in s.features
    m = inject(s, *extension(s))
    assert m.feature_available_ms == s.feature_available_ms and m.missing_flags["h5.g_v_range"]
    assert inject(s, {"g_t_a": 1.0}, s.decision_ms).features["h5.g_t_a"] == 1
    for state, values, t in (
        (s, {"g_t_a": 1.0}, None),
        (m, {"g_v_range": None}, None),
        (s, {"g_t_a": 1.0}, s.decision_ms + 1),
        (s, {"h5.a": None}, None),
    ):
        with pytest.raises(ResearchError):
            inject(state, values, t)
    assert m.episode_id == s.episode_id and all(
        not any("." in k for k in v.missing) for v in row.outcomes
    )


def test_oracle_and_paired_unknown():
    path = PATHS[0]
    b = tape(path.probes)
    row = next(labels(b, study._project(b, path)[0], path))
    flat, *active = row.outcomes
    loss = replace(row, outcomes=(flat, *(replace(v, net_usdt=D(-1), net_r=D(-1)) for v in active)))
    win = replace(
        loss,
        state=replace(row.state, episode_id="win"),
        outcomes=(flat, replace(active[0], net_usdt=D(10), net_r=D("0.2")), *loss.outcomes[2:]),
    )
    unknown = replace(
        win,
        state=replace(row.state, episode_id="unknown"),
        outcomes=(flat, active[0].unknown("GAP"), *active[1:]),
        exclusion="GAP",
        max_maturity_ms=None,
    )
    result = report.oracle([loss, win, unknown])
    assert result["flat_optimal_share"] == D(".5") and result["mean_net_usdt"] == 5
    assert result["complete"] == 2 and result["unsupported_share"] > 0
    assert result["episode_overlap_rate"] == result["top_3_move_gain_share"] == 1
    assert result["mean_net_r_at_usdt_winner"] == D(".1")
    assert report.oracle([unknown])["mean_net_usdt"] is None
    selected = {"unknown": "FLAT", "win": "FLAT"}
    lift = report.lift([win, unknown], selected, dict.fromkeys(selected, ACTIONS[0]))
    assert lift["skipped_peer_net_usdt"] == 10 and lift["unknown_skips"] == 1
    assert lift["net_usdt_lift_per_supported_origin"] == -10


def test_reversals():
    def paths(i, a):
        return {
            "scenario_id": i,
            "L3": {"accounts": {"x": {"net_return": a}, "y": {"net_return": ZERO}}},
        }

    result = report.reversals([paths("base", D(1)), paths("cost", D(-1)), paths("unknown", None)])
    assert result[0]["winner_by_path"] == {"x": ["base"], "y": ["cost"]}


def test_metadata_rejects_unpinned_before_loading(tmp_path):
    from quant_research.r22.s2_h3_data import verify_metadata

    (tmp_path / "inventory_v1.json").write_text("{}")
    with pytest.raises(ResearchError, match="Pin mismatch"):
        verify_metadata(tmp_path, tmp_path)


def test_stage_a3_fast_grouped_labels_and_parallel_accounts_exact_parity():
    ref_cache = {}
    baseline = study.run_study(
        tape,
        PINS,
        paths=PATHS,
        cache=ref_cache,
        use_fast_replay=False,
        label_workers=1,
        account_workers=1,
    )
    fast_cache = {}
    integrated = study.run_study(
        tape,
        PINS,
        paths=PATHS,
        cache=fast_cache,
        use_fast_replay=True,
        label_workers=2,
        account_workers=4,
    )
    assert study.serialize(baseline) == study.serialize(integrated)
    assert len(integrated["scenarios"]) == 16
    assert sum(len(s["L3"]["accounts"]) for s in integrated["scenarios"]) == 160
    # Second invocation with populated cache hits all 16 cached label batches cleanly.
    cached_again = study.run_study(
        tape,
        PINS,
        paths=PATHS,
        cache=fast_cache,
        use_fast_replay=True,
        label_workers=2,
        account_workers=2,
    )
    assert all(s["cache_hit"] for s in cached_again["scenarios"])
    for kwargs in (
        {"label_workers": 0},
        {"account_workers": 0},
        {"account_workers": 5},
    ):
        with pytest.raises(ResearchError):
            study.run_study(tape, PINS, paths=PATHS[:1], **kwargs)
