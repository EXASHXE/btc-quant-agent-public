"""Offline parity and read-only projection tests for Wave II P1."""

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from _phase02_helpers import SYMBOL
from quant_research.strategy_lab.prospective_scorecard import (
    CausalOutcome,
    ProspectiveScorecard,
    ProspectiveSignal,
)
from quant_research.strategy_lab.regime_router import SHADOW_STRATEGY_IDS
from quant_research.strategy_lab.shadow_strategies import SHADOW_SIGNAL_REASON
from quant_research.strategy_lab.strategy_runtime import FixtureInputProvider, StrategyRuntime
from quant_research.strategy_lab.strategy_selection import SelectionManager
from test_s9_strategy_runtime import _make_generation_for_cycle, _private_dir

from quant_core.model import STRATEGY
from quant_core.monitoring_contracts import utc_timestamp

TICK = 1_735_689_600_000
PUBLICATION = "a" * 64


def test_cycle_lineage_and_matched_shadow_export(tmp_path):
    private_state = _private_dir(tmp_path / "state")
    runtime = StrategyRuntime(
        selection_manager=SelectionManager(),
        input_provider=FixtureInputProvider(lambda cycle, symbols: _make_generation_for_cycle(
            cycle_ms=cycle, symbols=symbols,
        )),
        shadow_root=_private_dir(private_state / "shadow"),
        legacy_state_dir=_private_dir(private_state / "legacy"),
    )
    result = runtime.run_cycle(TICK, now_utc=datetime.fromtimestamp(TICK / 1000, UTC), symbols=(SYMBOL,))
    assert Path(result.cycle_receipt_path).is_file()

    path = private_state / "scorecard.sqlite"
    score = ProspectiveScorecard(path)
    created, expiry = utc_timestamp(TICK + 1), utc_timestamp(TICK + 900_000)
    b2 = ProspectiveSignal("b" * 64, SYMBOL, utc_timestamp(TICK), "c" * 64, PUBLICATION, STRATEGY,
                           "WATCH", "LONG", "100", "90", "110", "1", expiry, created, "DETERMINISTIC_WATCH")
    shadow = replace(b2, sample_id="d" * 64, source_card_id="e" * 64, strategy_id=SHADOW_STRATEGY_IDS[0],
                     target_price=None, fee_bps=None, eligibility_reason=SHADOW_SIGNAL_REASON)
    score.capture((b2, shadow, replace(shadow, sample_id="f" * 64, source_publication_sha256="9" * 64)))
    score.complete(b2.sample_id, CausalOutcome(
        "AMBIGUOUS", expiry, None, None, None, "AMBIGUOUS_CAUSAL_PATH",
    ))
    score.complete(shadow.sample_id, CausalOutcome(
        "COMPLETED", expiry, "450", "-100", None, "MFE_MAE_OBSERVATION",
    ))
    before = path.read_bytes()
    selection = {"symbol": SYMBOL, "tick_ms": TICK, "source_publication_sha256": PUBLICATION}
    export = ProspectiveScorecard.read_matched_comparison(path, **selection)
    match, *others = export["comparisons"]
    assert match["match_status"] == "MATCHED"
    assert match["b2"]["outcome_status"] == "AMBIGUOUS"
    assert match["shadow"]["outcome_status"] == "COMPLETED"
    assert match["shadow"]["hypothetical_net_return_bps"] is None
    assert all(pair["match_status"] == "SHADOW_SAMPLE_UNAVAILABLE" for pair in others)
    assert export["observation_contract"]["persisted_bar_finality_and_availability"] == "UNAVAILABLE"
    assert path.read_bytes() == before
    score.capture((replace(shadow, sample_id="7" * 64),))
    assert ProspectiveScorecard.read_matched_comparison(path, **selection)["comparisons"][0][
        "match_status"
    ] == "AMBIGUOUS_SAMPLE_IDENTITY"
