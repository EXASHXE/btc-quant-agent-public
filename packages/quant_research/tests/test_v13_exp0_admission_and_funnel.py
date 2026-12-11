"""Offline synthetic acceptance at the EXP-0 trust and measurement boundaries."""

import os
from dataclasses import asdict, replace
from decimal import Decimal as D
from hashlib import sha256
from types import MappingProxyType

import pytest

from quant_core.market_context.contracts import OiPoint
from quant_research.strategy_lab.regime_router_v2 import SQUEEZE_OI_SHADOW_V1, TREND_PULLBACK_SHADOW_V1
from quant_core.strategy_contracts import StrategyEvaluationInput
from quant_research._common import DAY, FRAMES, HOUR, ResearchError
from quant_research.attribution_diagnostics import (
    assess_horizon_confounding,
    check_comparison_compatibility,
    compare_against_anchor,
)
from quant_research.exit_contract import (
    INTRADAY_STAGED_EXIT_V1,
    STAGED_EXIT_CONTRACTS,
    STUDY2_PURE_RANGE_STAGED_24H_V1,
    common_stop_wrapper_hash,
)
from quant_research.exp0_admission import (
    ADMISSION_DOMAIN,
    RESULT_DOMAIN,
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
    BYPASSED_NO_HISTORICAL_L2,
    FROZEN_B2,
    B2Predicates,
    BlindedGroup,
    BlindedObservation,
    BlindedOpportunity,
    BlindedPair,
    CausalPublication,
    DecisionCut,
    ExecutionState,
    LaneSpec,
    PublicationStatus,
    _oi_masks,
    audit_funnel,
    tally_blinded_execution,
)
from quant_research.interfaces import Decision, EntrySignal, ExitPlan, StrategySpec, TradeIntent
from quant_research.multi_horizon_replay import (
    Exp0Arm,
    Exp0ReplayRunner,
    exp0_scenario_hash,
    frozen_entry_receipt_hash,
    verify_exp0_replay,
)
from quant_research.records import Funding, Kline, LookaheadError, MarketSlice
from quant_research.simulator import NEXT_BAR_OPEN, SimulationConfig

M5 = FRAMES["5m"]
START = 200 * DAY
WARMUP = START - 120 * HOUR
END = START + 60 * HOUR
CUT = START + M5
RISK_HOLD = 12 * HOUR
SYMBOL = "BTCUSDT"
CONTROLLER_KEY = bytes(range(32))
RUNNER_KEY = bytes(range(32, 64))
OTHER_KEY = bytes(range(64, 96))


def pin(text):
    return sha256(text.encode()).hexdigest()


def bar(close_ms, frame="5m", price=D(100), *, high=None, low=None, volume=D(10)):
    return Kline(
        SYMBOL,
        frame,
        close_ms - FRAMES[frame],
        close_ms,
        close_ms,
        price,
        price + 1 if high is None else high,
        price - 1 if low is None else low,
        price,
        volume,
    )


class SyntheticSignal:
    def __init__(self, name, side, cut, min_price=D(90)):
        self.spec = StrategySpec(
            name,
            "1",
            "SYNTHETIC",
            (),
            "SIGNED_FIXTURE_TRIGGER",
            "RUNNER_COMMON_STOP",
            parameters={"side": side, "cut": cut, "min_price": min_price},
            warmup_bars={"5m": 1},
        )
        self.cut, self.side, self.min_price = cut, side, min_price

    def reset(self, _):
        pass

    def evaluate(self, market):
        if market.decision_ms != self.cut or market.bars["5m"][-1].close < self.min_price:
            return (Decision(market.symbol, market.decision_ms, "NO_SIGNAL"),)
        entry = EntrySignal(
            self.spec.strategy_id,
            market.symbol,
            market.decision_ms,
            self.side,
            "TEST",
            "SYNTHETIC",
            D(90),
            D(110),
            market.decision_ms + HOUR,
        )
        # An intentionally different native stop must never enter the replay.
        return (
            Decision(
                market.symbol,
                market.decision_ms,
                "EXECUTABLE",
                intent=TradeIntent(entry, ExitPlan(D(89), (), D(11), HOUR)),
            ),
        )


def factory(name, *, side="LONG", cut=CUT):
    return lambda: SyntheticSignal(name, side, cut)


def projection(root, *, mutate=None, guard=RISK_HOLD, gap=None, execution_bar=None):
    root.mkdir(exist_ok=True)
    plan = {
        "schema": "EXP0_PARTITION_PLAN_V1",
        "cohort": "SYNTHETIC-EXP0",
        "fold": "01",
        "partition": "WF1",
        "venue": "SYNTHETIC",
        "symbols": [SYMBOL],
        "start_ms": START,
        "end_ms": END,
        "warmup_start_ms": WARMUP,
        "holdout_seal": pin("sealed exclusion"),
        "holdout_start_ms": END + 5 * DAY,
        "purge_ms": guard,
        "embargo_ms": guard,
        "guard_ms": guard,
        "previous_partition_end_ms": WARMUP,
        "excluded_decision_ms": list(range(END - guard, END, M5)),
    }
    config = SimulationConfig(START, END, quantity=D("1.016"), execution_mode=NEXT_BAR_OPEN)
    series = []
    for frame in ("5m", "4h", "15m"):
        width = FRAMES[frame]
        times = range(WARMUP + width, END, width)
        rows = [
            canonical_value(
                execution_bar(cut)
                if execution_bar is not None and frame == "5m"
                else bar(cut, frame, D(101) if frame == "5m" and cut == mutate else D(100))
            )
            for cut in times
            if frame != "5m" or cut != gap
        ]
        series.append(
            ("BAR", frame, width, "FINAL_BAR", rows, [gap] if gap and frame == "5m" else [])
        )
    series.append(
        (
            "FILTERS",
            "event",
            0,
            "SYNTHETIC_REFERENCE",
            [
                {
                    "symbol": SYMBOL,
                    "instrument": "FIXTURE-1",
                    "effective_ms": WARMUP,
                    "available_ms": WARMUP,
                    "tick": "0.03",
                    "lot": "0.01",
                }
            ],
            [],
        )
    )
    cadence = 8 * HOUR
    fund_times = range((WARMUP + cadence - 1) // cadence * cadence, END, cadence)
    series.append(
        (
            "FUNDING",
            "event",
            cadence,
            "ARCHIVED_MARK",
            [canonical_value(Funding(SYMBOL, t, t, D("0.0001"), D(100), 8)) for t in fund_times],
            [],
        )
    )
    entries = []
    for kind, frame, width, fidelity, rows, gaps in sorted(series):
        raw = canonical_json(rows)
        chunk = f"{kind}-{frame}.json"
        (root / chunk).write_bytes(raw)
        metadata = {
            "venue": "SYNTHETIC",
            "symbol": SYMBOL,
            "frame": frame,
            "class": kind,
            "instrument": "FIXTURE-1",
            "source": "SYNTHETIC_FIXTURE",
            "parser": "JCS_JSON_V1",
            "normalization": "EXP0_NATIVE_ROWS_V1",
            "fidelity": fidelity,
            "warmup_start_ms": WARMUP,
            "label_start_ms": START,
            "label_end_ms": END,
            "cadence_ms": width,
            "rows": len(rows),
            "gaps_ms": gaps,
            "revisions": [],
            "chunks": [{"id": chunk, "source_sha256": sha256(raw).hexdigest(), "rows": len(rows)}],
        }
        metadata["series_sha256"] = series_digest(metadata, rows)
        entries.append(metadata)
    manifest = {
        "schema": "EXP0_DATASET_MANIFEST_V1",
        "series": entries,
        "tape_sha256": tape_digest(entries),
        "absent_classes": ["DEPTH", "QUOTE", "TRADE"],
    }
    trust = AdmissionTrust(
        "CONTROLLER-SYNTHETIC",
        public_key_bytes(CONTROLLER_KEY),
        "OWNER-SYNTHETIC-AUTH",
        "RUNNER-SYNTHETIC",
        public_key_bytes(RUNNER_KEY),
        "e" * 40,
        pin("build"),
        root,
        plan["holdout_seal"],
        plan["holdout_start_ms"],
    )
    return trust, plan, manifest, config


def issue(
    trust,
    plan,
    manifest,
    config,
    arms,
    comparisons=(),
    *,
    frozen=None,
    mutate=None,
    signer=CONTROLLER_KEY,
):
    manifest_bytes, plan_bytes = canonical_json(manifest), canonical_json(plan)
    body = {
        "schema": "EXP0_ADMISSION_V1",
        "scope": "EXP0_SYNTHETIC_ONLY",
        "controller_id": trust.controller_id,
        "owner_ref": trust.owner_ref,
        "runner_id": trust.runner_id,
        "admission_id": "AUTH-SYNTHETIC-1",
        "valid_from_ms": 100,
        "valid_until_ms": 200,
        "manifest_sha256": sha256(manifest_bytes).hexdigest(),
        "partition_plan_sha256": sha256(plan_bytes).hexdigest(),
        "source_commit": trust.source_commit,
        "build_digest": trust.build_digest,
        "fidelity": "BAR_MODELED_REPLAY",
        "cutoff": "AVAILABLE_AT_OR_BEFORE_DECISION",
        "input_classes": ["BAR", "FILTERS", "FUNDING"],
        "arms": {
            name: {
                "spec_sha256": arm.strategy_factory().spec.spec_hash,
                "wrapper_sha256": common_stop_wrapper_hash(arm.risk_hold_ms),
                "exit_sha256": arm.exit_contract.contract_hash,
                "frozen_entry_sha256": frozen,
            }
            for name, arm in arms.items()
        },
        "comparisons": [
            {"anchor": left, "candidate": right, "axis": axis} for left, right, axis in comparisons
        ],
        "scenario_sha256": exp0_scenario_hash(config, RISK_HOLD),
    }
    if mutate:
        mutate(body)
    return {
        "envelope": sign_envelope(ADMISSION_DOMAIN, body, signer),
        "manifest": manifest_bytes,
        "partition_plan": plan_bytes,
    }


@pytest.fixture
def synthetic(tmp_path):
    trust, plan, manifest, config = projection(tmp_path / "projection")
    arms = {
        "a": Exp0Arm(factory("A"), INTRADAY_STAGED_EXIT_V1, RISK_HOLD),
        "b": Exp0Arm(factory("B", cut=0), INTRADAY_STAGED_EXIT_V1, RISK_HOLD),
    }
    return trust, plan, manifest, config, arms


def replay_pair(synthetic):
    trust, _plan, _manifest, config, arms = synthetic
    inputs = issue(*synthetic, [("a", "b", "ENTRY")])
    runner = Exp0ReplayRunner(trust, RUNNER_KEY, arms, clock_ms=lambda: 150)
    return (
        runner.replay(**inputs, arm_id="a", config=config),
        runner.replay(**inputs, arm_id="b", config=config),
    )


def test_canonical_jcs_and_ed25519_round_trip(synthetic, monkeypatch):
    trust, _plan, manifest, config, arms = synthetic
    assert canonical_json({"\ue000": 1, "\U00010000": D("1.2300"), "a": D("-0.0")}) == (
        '{"a":"0","\U00010000":"1.23","\ue000":1}'.encode()
    )
    assert parse_canonical(b'{"a":0,"b":"0.001"}') == {"a": 0, "b": "0.001"}
    inputs = issue(*synthetic, [("a", "b", "ENTRY")])
    actual_open = os.open
    opened = []

    def track(path, flags, *args, **kwargs):
        if str(path).endswith(".json"):
            opened.append(path)
        return actual_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", track)
    runner = Exp0ReplayRunner(trust, RUNNER_KEY, arms, clock_ms=lambda: 150)
    a = runner.replay(**inputs, arm_id="a", config=config)
    assert len(opened) == len(set(opened)) == len(manifest["series"])
    assert verify_exp0_replay(a, trust)["tape_sha256"] == manifest["tape_sha256"]
    assert len(a.result.trades) == 1
    (trade,) = a.result.trades
    assert trade.opened.quantity == D("1.01")
    assert trade.intent.exit.hard_stop == D("96.00")
    assert trade.intent.entry.expires_ms == CUT + 4 * HOUR
    assert [t.price for t in trade.intent.exit.targets] == [D("104.79"), D("108.78")]
    assert trade.opened.time_ms == CUT
    assert trade.closed_ms == CUT + RISK_HOLD
    assert all(row.time_ms > CUT for row in trade.funding)

    b = runner.replay(**inputs, arm_id="b", config=config)
    assert not b.result.trades
    assert verify_exp0_replay(b, trust)["evidence_state"] == "VERIFIED_NO_ENTRY"
    assert check_comparison_compatibility(a, b, exp0_trust=trust)["compatible"]
    comparison = compare_against_anchor(
        anchor_id="a",
        anchor_item=a,
        candidate_id="b",
        candidate_item=b,
        exp0_trust=trust,
    )
    assert comparison["horizon_attribution"]["horizon_confounding_status"] == (
        "COMMON_HORIZON_ENTRY_ISOLATED"
    )


@pytest.mark.parametrize(
    "raw",
    [
        b'{"a":1,"a":2}',
        b'{"a":1.0}',
        b'{"a":9007199254740992}',
        b'{"a":-0}',
        b'{"a":"\\ud800"}',
        b'{ "a":1}',
        b"\xff",
        b'{"a":NaN}',
    ],
)
def test_noncanonical_json_rejected(raw):
    with pytest.raises(ResearchError):
        parse_canonical(raw)


@pytest.mark.parametrize(
    "failure",
    [
        "signer",
        "digest",
        "expired",
        "revoked",
        "owner",
        "unknown",
        "partition",
        "symbol",
        "config",
        "prepared",
        "unsupported",
    ],
)
def test_authority_fails_before_open(synthetic, monkeypatch, failure):
    trust, plan, manifest, config, arms = synthetic
    options = {}
    now = 150
    if failure == "signer":
        options["signer"] = OTHER_KEY
    elif failure == "digest":
        options["mutate"] = lambda body: body.update(manifest_sha256=pin("caller digest"))
    elif failure == "expired":
        now = 200
    elif failure == "revoked":
        trust = replace(trust, revoked_admissions=frozenset(("AUTH-SYNTHETIC-1",)))
    elif failure == "owner":
        options["mutate"] = lambda body: body.update(owner_ref="SELF-AUTHORIZED")
    elif failure == "unknown":
        options["mutate"] = lambda body: body.update(unexpected=True)
    elif failure == "partition":
        plan["partition"] = "final-holdout"
    elif failure == "symbol":
        plan["symbols"] = ["ETHUSDT"]
    elif failure == "unsupported":
        options["mutate"] = lambda body: body.update(
            input_classes=["BAR", "DEPTH", "FILTERS", "FUNDING"]
        )
    inputs = issue(trust, plan, manifest, config, arms, **options)
    if failure == "config":
        config = replace(config, entry_delay_bars=1)
    if failure == "prepared":
        inputs["prepared"] = object()
    runner = Exp0ReplayRunner(trust, RUNNER_KEY, arms, clock_ms=lambda: now)

    def fail_open(*_args, **_kwargs):
        pytest.fail("authorization failure reached filesystem open")

    monkeypatch.setattr(os, "open", fail_open)
    with pytest.raises(TypeError if failure == "prepared" else ResearchError):
        runner.replay(**inputs, arm_id="a", config=config)


@pytest.mark.parametrize(
    "failure",
    [
        "same_count",
        "source_swap",
        "normalized",
        "extra",
        "alias",
        "link",
        "traversal",
        "symlink",
        "duplicate",
        "unsafe_json",
        "decimal",
        "availability",
        "warmup",
        "funding",
        "filters",
        "root",
    ],
)
def test_projection_mutations_rejected(synthetic, failure):
    trust, plan, manifest, config, arms = synthetic
    root = trust.data_root
    series = next(
        item for item in manifest["series"] if (item["class"], item["frame"]) == ("BAR", "5m")
    )
    if failure in {"funding", "filters"}:
        series = next(item for item in manifest["series"] if item["class"].lower() == failure)
    (chunk,) = series["chunks"]
    path = root / chunk["id"]
    if failure == "extra":
        (root / "extra.json").write_bytes(b"[]")
    elif failure == "alias":
        old_path = path
        chunk["id"] = "Final_Hold-Out.json"
        old_path.rename(root / chunk["id"])
    elif failure == "traversal":
        chunk["id"] = "../BAR-5m.json"
    elif failure == "symlink":
        target = root.parent / "outside.json"
        path.rename(target)
        path.symlink_to(target)
    elif failure == "link":
        os.link(path, root.parent / "outside.json")
    elif failure == "source_swap":
        path.write_bytes((root / "BAR-4h.json").read_bytes())
    elif failure == "root":
        alias = root.parent / "alias"
        alias.symlink_to(root, target_is_directory=True)
        trust = replace(trust, data_root=alias)
    else:
        rows = parse_canonical(path.read_bytes())
        if failure in {"same_count", "normalized"}:
            rows[-1]["close"] = "100.1"
        elif failure == "duplicate":
            rows[-1] = rows[-2]
        elif failure == "decimal":
            rows[-1]["close"] = "100.00"
        elif failure == "availability":
            rows[-1]["available_ms"] += M5
        elif failure == "warmup":
            for field in ("open_ms", "close_ms", "available_ms"):
                rows[0][field] -= M5
        elif failure == "funding":
            rows[-1]["rate"] = "0.0002"
        elif failure == "filters":
            rows[-1]["tick"] = "0.04"
        raw = b'[{"a":1,"a":2}]' if failure == "unsafe_json" else canonical_json(rows)
        path.write_bytes(raw)
        if failure not in {"same_count", "funding", "filters"}:
            chunk["source_sha256"] = sha256(raw).hexdigest()
            if failure != "normalized":
                series["series_sha256"] = series_digest(series, rows)
                manifest["tape_sha256"] = tape_digest(manifest["series"])
    signed = issue(trust, plan, manifest, config, arms)
    with pytest.raises(ResearchError):
        admit_tape(
            trust, signed["envelope"], signed["manifest"], signed["partition_plan"], now_ms=150
        )


def test_signed_results_reject_swaps_unsigned_and_forged_empty(synthetic):
    trust = synthetic[0]
    a, b = replay_pair(synthetic)
    for fake in (
        a.result,
        replace(a, result=replace(a.result, trades=())),
        replace(a, result=replace(a.result, decisions=b.result.decisions)),
        replace(a, provenance=b.provenance),
        replace(
            a, provenance=sign_envelope(RESULT_DOMAIN, verify_exp0_replay(a, trust), OTHER_KEY)
        ),
        replace(b, result=replace(b.result, execution_coverage=())),
    ):
        assert not check_comparison_compatibility(a, fake, exp0_trust=trust)["compatible"]
    assert not check_comparison_compatibility(
        a,
        b,
        exp0_trust=trust,
        anchor_manifest_hash=pin("caller override"),
    )["compatible"]
    body = parse_canonical(a.provenance)
    body["body"]["max_hold_ms"] += 1
    assert not check_comparison_compatibility(
        replace(a, provenance=canonical_json(body)),
        b,
        exp0_trust=trust,
    )["compatible"]
    assert assess_horizon_confounding(a.result, b.result)["exit_structure_matched"] is None


def test_future_rows_do_not_change_prior_decisions(tmp_path, synthetic):
    trust, _plan, _manifest, cfg, arms = synthetic
    a, _ = replay_pair(synthetic)
    future = START + 2 * HOUR
    new = projection(tmp_path / "new-projection", mutate=future)
    new_trust = new[0]
    runner = Exp0ReplayRunner(new_trust, RUNNER_KEY, arms, clock_ms=lambda: 150)
    b = runner.replay(**issue(*new, arms, [("a", "b", "ENTRY")]), arm_id="a", config=cfg)
    assert (
        verify_exp0_replay(a, trust)["tape_sha256"] != verify_exp0_replay(b, trust)["tape_sha256"]
    )
    assert tuple(row for row in a.result.decisions if row.decision_ms < future) == tuple(
        row for row in b.result.decisions if row.decision_ms < future
    )
    result = check_comparison_compatibility(a, b, exp0_trust=trust)
    assert result["mismatch_reasons"] == ("EXP0_COMMON_INPUT_MISMATCH",)


def test_exit_equivalence_is_exact_and_time_cap_uses_frozen_receipts(tmp_path):
    base = INTRADAY_STAGED_EXIT_V1
    cap = STUDY2_PURE_RANGE_STAGED_24H_V1
    assert len(STAGED_EXIT_CONTRACTS) == 5
    assert base.time_cap_hash == cap.time_cap_hash
    for changed in (
        replace(base, max_hold_ms=base.max_hold_ms + 1),
        replace(base, stop=replace(base.stop, multiplier=D("2.01"))),
        replace(base, targets=(replace(base.targets[0], r_multiple=D("1.21")), base.targets[1])),
        replace(base, trail=replace(base.trail, multiplier=D("1.81"))),
        replace(base, trail=replace(base.trail, lookback=33)),
        replace(base, rounding="ROUND_TO_NEAREST_TICK"),
        replace(base, event_precedence=base.event_precedence[::-1]),
        replace(base, target_fee_role="TAKER"),
    ):
        assert changed.contract_hash != base.contract_hash
    trust, plan, manifest, config = projection(tmp_path / "projection", guard=48 * HOUR)
    shared = factory("SHARED", side="SHORT")
    arms = {"a": Exp0Arm(shared, base, RISK_HOLD), "b": Exp0Arm(shared, cap, RISK_HOLD)}
    runner = Exp0ReplayRunner(trust, RUNNER_KEY, arms, clock_ms=lambda: 150)
    seed = runner.replay(**issue(trust, plan, manifest, config, arms), arm_id="a", config=config)
    assert seed.result.trades[0].intent.exit.hard_stop == D("104.01")
    fixed = frozen_entry_receipt_hash(seed.result)
    pairs = [("a", "b", "TIME_CAP")]
    inputs = issue(trust, plan, manifest, config, arms, pairs, frozen=fixed)
    a, b = (runner.replay(**inputs, arm_id=name, config=config) for name in ("a", "b"))
    assert a.result.trades[0].initial_risk == b.result.trades[0].initial_risk
    assert b.result.trades[0].closed_ms - a.result.trades[0].closed_ms == RISK_HOLD
    assert assess_horizon_confounding(a, b, exp0_trust=trust)["horizon_confounding_status"] == (
        "COMMON_ENTRY_EXIT_ISOLATED"
    )
    with pytest.raises(ResearchError, match="frozen entry receipts"):
        runner.replay(
            **issue(trust, plan, manifest, config, arms, pairs, frozen=pin("forged")),
            arm_id="a",
            config=config,
        )
    with pytest.raises(ResearchError, match="undeclared"):
        runner.replay(
            **issue(trust, plan, manifest, config, arms, [("a", "b", "ENTRY")]),
            arm_id="a",
            config=config,
        )


def market(cut, *, rising=True, flat=False):
    bars = {}
    for frame in ("1d", "4h", "1h", "15m", "5m"):
        w = FRAMES[frame]
        latest = cut // w * w
        rows = []
        for i in range(65):
            slope = D(i) / 2 if rising else -D(i) / 2
            rows.append(bar(latest - (64 - i) * w, frame, D(100) if flat else D(100) + slope))
        bars[frame] = tuple(rows)
    return MarketSlice(SYMBOL, cut, bars)


def test_funnel_conservation_route_and_outcome_free_input():
    cuts = tuple(
        DecisionCut("cohort", "fold1", "SYNTHETIC", SYMBOL, START + i * M5) for i in range(9)
    )
    episode = pin("episode")

    def pub(i, *, status=PublicationStatus.VALID, snapshot=True, b2=None):
        cut = cuts[i]
        return CausalPublication(
            cut,
            pin(f"publication {i}"),
            status,
            cut.decision_ms,
            market(cut.decision_ms) if snapshot else None,
            cut.decision_ms,
            b2=b2,
        )

    publications = [
        pub(1, status=PublicationStatus.INVALID),
        pub(2, status=PublicationStatus.DUPLICATE),
        pub(3, snapshot=False),
        pub(4, b2=B2Predicates(False, None, None, None, None)),
        pub(5, b2=B2Predicates(True, False, False, None, None)),
        pub(6, b2=B2Predicates(True, True, False, None, None)),
        pub(7, b2=B2Predicates(True, True, True, True, True, episode)),
        pub(8, b2=B2Predicates(True, True, True, True, True, episode)),
    ]
    lane = LaneSpec(FROZEN_B2, pin("b2"))
    audit = audit_funnel(cuts, publications, (lane,), stage_2a=True)
    assert all(row.route == BYPASSED_NO_HISTORICAL_L2 for row in audit.rows)
    assert all(row.regime is None or row.regime[-1] == "UNKNOWN" for row in audit.rows)
    assert [row.first_failure for row in audit.rows] == [
        "PUBLICATION_ABSENT",
        "PUBLICATION_INVALID",
        "PUBLICATION_DEDUP_SUPPRESSED",
        "PUBLICATION_LINEAGE_UNAVAILABLE",
        "REGIME_NOT_DIRECTIONAL",
        "NO_FAMILY_MATCH",
        "TRIGGER_UNCONFIRMED",
        None,
        "CANDIDATE_DEDUP_SUPPRESSED",
    ]
    counts = audit.global_counts
    assert [
        counts[key]
        for key in (
            "scheduled",
            "valid",
            "input_ready",
            "regime",
            "admitted",
            "strategy_input_complete",
            "candidate",
            "dedup_eligible_candidate",
        )
    ] == [9, 6, 5, 5, 5, 5, 2, 1]
    assert counts["check:TRIGGER_UNCONFIRMED"] == 3
    assert counts["reason:TRIGGER_UNCONFIRMED"] == 2
    assert sum(value for key, value in counts.items() if key.startswith("first_failure:")) + 1 == 9
    assert audit_funnel(cuts[::-1], publications[::-1], (lane,), stage_2a=True).layer_digest == (
        audit.layer_digest
    )
    stage_b = audit_funnel(cuts, publications, (lane,), stage_2a=False)
    assert stage_b.rows[-1].first_failure == "LIQUIDITY_UNKNOWN"
    with pytest.raises(LookaheadError):
        MarketSlice(SYMBOL, START, {"5m": (bar(START + M5),)})


def test_er_and_oi_diagnostics_use_fixed_denominators():
    cut = DecisionCut("cohort", "fold", "SYNTHETIC", SYMBOL, START)
    view = market(START)
    item = CausalPublication(cut, pin("p"), PublicationStatus.VALID, START, view, START)
    lanes = (
        LaneSpec(TREND_PULLBACK_SHADOW_V1, pin("trend")),
        LaneSpec(SQUEEZE_OI_SHADOW_V1, pin("squeeze")),
    )
    audit = audit_funnel((cut,), (item,), lanes, stage_2a=True)
    by_lane = {row.lane.strategy_id: row for row in audit.rows}
    assert by_lane[TREND_PULLBACK_SHADOW_V1].er_overlap[:4] == (True, True, True, True)
    assert by_lane[TREND_PULLBACK_SHADOW_V1].er_overlap[4] is not None
    assert by_lane[SQUEEZE_OI_SHADOW_V1].router_low is False
    assert audit.global_counts["scheduled"] == 2
    assert audit.opportunity_counts["scheduled"] == 1
    inputs = StrategyEvaluationInput(
        pin("generation"),
        START,
        START,
        SYMBOL,
        "TEST",
        "SYNTHETIC",
        pin("publication"),
        view.bars,
        (),
        (),
        MappingProxyType({}),
    )
    previous = OiPoint(
        SYMBOL,
        START - 2 * M5,
        START - M5,
        START - M5,
        D(100),
        unit="BASE_ASSET",
        base_asset="BTC",
        unit_evidence_sha=pin("unit"),
        unit_available_ms=START - 3 * M5,
    )
    latest = replace(
        previous, event_ms=START - M5, receipt_ms=START, available_ms=START, quantity=D(109)
    )
    assert _oi_masks((previous, latest), inputs, START) == ("OI_ELIGIBLE", "OI_ELIGIBLE", "OI_LAG")
    assert _oi_masks((previous,), inputs, START) == ("OI_STALE",) * 3
    assert _oi_masks((), inputs, START) == ("OI_MISSING_OR_UNCERTIFIED",) * 3
    assert (
        _oi_masks((previous, replace(latest, unit="CONTRACT")), inputs, START)
        == ("OI_WRONG_UNIT",) * 3
    )
    assert (
        _oi_masks((previous, replace(latest, quantity=D(111))), inputs, START)
        == ("OI_VOLUME_VIOLATION",) * 3
    )


def test_blinded_tally_emits_counts_only_and_conserves():
    group = BlindedGroup("wf1", SYMBOL, "arm-a")
    grid = tuple(BlindedOpportunity(group, pin(str(i))) for i in range(6))
    peer = BlindedGroup("wf1", SYMBOL, "arm-b")
    peer_grid = tuple(BlindedOpportunity(peer, key.opportunity_digest) for key in grid[:3])
    observations = [
        BlindedObservation(grid[0], ExecutionState.COMPLETE_FILL, True, pin("entry")),
        BlindedObservation(grid[1], ExecutionState.VERIFIED_NO_FILL),
        BlindedObservation(grid[2], ExecutionState.WITHIN_WINDOW_CENSORED, True),
        BlindedObservation(grid[3], ExecutionState.DUPLICATE),
        BlindedObservation(peer_grid[0], ExecutionState.COMPLETE_FILL, True, pin("entry")),
        BlindedObservation(peer_grid[1], ExecutionState.COMPLETE_FILL, True, pin("other entry")),
        BlindedObservation(peer_grid[2], ExecutionState.VERIFIED_NO_FILL),
    ]
    tally, peer_tally = tally_blinded_execution(
        (*grid, *peer_grid),
        observations,
        planned_boundary_exclusions=(grid[4],),
        pairs=tuple(
            BlindedPair(a, b, require_frozen_entry=i == 0)
            for i, (a, b) in enumerate(zip(grid, peer_grid))
        ),
    )
    assert (peer_tally.valid_pairs, peer_tally.invalid_pairs) == (2, 1)
    assert tally.scheduled == tally.complete + tally.excluded + tally.unavailable == 6
    assert (
        tally.complete_fills,
        tally.verified_no_fill,
        tally.valid_pairs,
        tally.invalid_pairs,
    ) == (1, 1, 2, 1)
    assert (tally.planned_boundary_exclusions, tally.within_window_censoring, tally.covered) == (
        1,
        1,
        3,
    )
    assert set(asdict(tally)) == {
        "group",
        "scheduled",
        "complete",
        "complete_fills",
        "verified_no_fill",
        "valid_pairs",
        "invalid_pairs",
        "excluded",
        "planned_boundary_exclusions",
        "duplicate_exclusions",
        "unavailable",
        "within_window_censoring",
        "covered",
    }
    with pytest.raises(ResearchError):
        tally_blinded_execution((*grid, *peer_grid), [*observations, observations[0]])
    with pytest.raises(ResearchError):
        tally_blinded_execution(
            grid,
            [BlindedObservation(grid[4], ExecutionState.VERIFIED_NO_FILL)],
            planned_boundary_exclusions=(grid[4],),
        )


@pytest.mark.parametrize("case", ["simultaneous", "gap", "partials"])
def test_signed_replay_exit_ordering_and_conformance(tmp_path, case):
    def price(close_ms):
        if close_ms == CUT + M5:
            if case == "simultaneous":
                return bar(close_ms, high=D(106), low=D(95))
            if case == "partials":
                return bar(close_ms, high=D(105), low=D(99))
        if case == "gap" and close_ms == CUT + 2 * M5:
            return bar(close_ms, price=D(94))
        if case == "partials" and close_ms == CUT + 2 * M5:
            # TP1 is already booked and the 15m update is visible at this close.
            return bar(close_ms, price=D(103), high=D(104), low=D(102))
        if case == "partials" and close_ms == CUT + 3 * M5:
            return bar(close_ms, price=D(102), high=D(103), low=D(100))
        return bar(close_ms)

    trust, plan, manifest, config = projection(tmp_path / "projection", execution_bar=price)
    arms = {"a": Exp0Arm(factory("A"), INTRADAY_STAGED_EXIT_V1, RISK_HOLD)}
    runner = Exp0ReplayRunner(trust, RUNNER_KEY, arms, clock_ms=lambda: 150)
    signed = runner.replay(**issue(trust, plan, manifest, config, arms), arm_id="a", config=config)
    (trade,) = signed.result.trades
    if case == "simultaneous":
        assert signed.result.ambiguous_intrabar_count == 1
        assert [fill.reason for fill in trade.exits] == ["HARD_STOP"]
    elif case == "gap":
        assert trade.exits[0].reason == "HARD_STOP"
        assert (trade.exits[0].reference_price, trade.closed_ms) == (D(94), CUT + M5)
    else:
        assert [fill.reason for fill in trade.exits] == ["TP1", "TRAILING_STOP"]
        assert trade.exits[0].quantity == trade.opened.quantity / 2
        assert trade.exits[-1].reference_price > trade.opened.price


def test_signed_empty_leg_with_gap_is_unavailable(tmp_path):
    trust, plan, manifest, config = projection(tmp_path / "projection", gap=CUT)
    arms = {
        "a": Exp0Arm(factory("A"), INTRADAY_STAGED_EXIT_V1, RISK_HOLD),
        "b": Exp0Arm(factory("B", cut=0), INTRADAY_STAGED_EXIT_V1, RISK_HOLD),
    }
    a, b = replay_pair((trust, plan, manifest, config, arms))
    assert not a.result.trades
    assert verify_exp0_replay(a, trust)["evidence_state"] == "UNAVAILABLE_OR_CENSORED_EVIDENCE"
    assert check_comparison_compatibility(a, b, exp0_trust=trust)["mismatch_reasons"] == (
        "EXP0_EVIDENCE_UNAVAILABLE",
    )


def test_er_veto_retains_otherwise_eligible_pullback_geometry():
    cut = DecisionCut("cohort", "fold", "SYNTHETIC", SYMBOL, START)
    bars = dict(market(START).bars)
    local = bars["4h"]
    closes = (129, 132, 130, 134, 132, 136, 132)
    bars["4h"] = local[:-7] + tuple(
        bar(row.close_ms, "4h", D(close)) for row, close in zip(local[-7:], closes, strict=True)
    )
    hourly = bars["1h"]
    bars["1h"] = hourly[:-2] + (bar(hourly[-2].close_ms, "1h", D("126.25")), hourly[-1])
    trigger = bars["15m"]
    bars["15m"] = trigger[:-2] + (
        bar(trigger[-2].close_ms, "15m", D(126)),
        replace(bar(START, "15m", D(129), low=D(126)), open=D(127)),
    )
    event = CausalPublication(
        cut,
        pin("publication"),
        PublicationStatus.VALID,
        START,
        MarketSlice(SYMBOL, START, bars),
        START,
    )
    lane = LaneSpec(TREND_PULLBACK_SHADOW_V1, pin("trend"))
    audit = audit_funnel((cut,), (event,), (lane,), stage_2a=True)
    (row,) = audit.rows
    assert row.er_overlap[0] and not row.er_overlap[1]
    assert row.er_overlap[-1]
    assert audit.global_counts["er_overlap:FAIL:PULLBACK"] == 1
    assert audit.global_counts["candidate"] == 0


def test_signed_settlement_at_entry_excluded_and_at_time_exit_counted(tmp_path):
    trust, plan, manifest, config = projection(tmp_path / "projection")
    contract = replace(INTRADAY_STAGED_EXIT_V1, max_hold_ms=8 * HOUR)
    arms = {"a": Exp0Arm(factory("A", cut=START), contract, RISK_HOLD)}
    runner = Exp0ReplayRunner(trust, RUNNER_KEY, arms, clock_ms=lambda: 150)
    signed = runner.replay(**issue(trust, plan, manifest, config, arms), arm_id="a", config=config)
    (trade,) = signed.result.trades
    (funding,) = trade.funding
    assert trade.opened.time_ms == START
    assert funding.time_ms == trade.closed_ms == START + 8 * HOUR
    assert trade.exits[-1].reason == "TIME_EXIT"
