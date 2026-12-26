"""Regression & micro-perf tests for Slice 1C (Runtime SQLite I/O, Feed Batching & Retention)."""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from quant_api.feed_v2.client import MarketFeedV2
from quant_api.feed_v2.features import (
    compute_hourly_gk_variance,
    compute_hourly_rv_semivariance,
)
from quant_api.feed_v2.parsers import (
    FIVE_MIN_MS,
    ONE_HOUR_MS,
    _parse_binance_decimal,
    parse_binance_kline_row,
    validate_taker_volume_identity,
)
from quant_api.feed_v2.store import HourlyFeatureCacheV2
from quant_api.pilot1_feed import HoldoutWarmupLocked
from quant_api.stores import ExecutionStore

from quant_core.execution_kernel import (
    EffectiveFilterSpec,
    ExecutionEventLedger,
    FillEvent,
    FundingEvent,
    IntentEvent,
    MarkoutEvent,
    OrderEvent,
    ReconciliationEvent,
    RiskStateEvent,
    build_offline_exchange_info_fixtures,
)
from quant_core.manifest_loader import ManifestLoader, compute_file_sha256
from quant_core.portfolio_v2 import (
    DEFAULT_S2_MAX_STALENESS_MS,
    REQUIRED_S2_SERIES_WAVE0,
    CandidateManifestV2,
    CatastropheStopSpecV2,
    ExecutionProfileSpecV2,
    HourlyFeatureBarV2,
)
from quant_core.rebalancer import PortfolioRebalancer
from quant_core.shadow.attribution import (
    PORTFOLIO_SHADOW_CYCLES_TABLE,
    PORTFOLIO_SHADOW_STATE_TABLE,
    PORTFOLIO_SHADOW_SUPPRESSED_TABLE,
    PORTFOLIO_SHADOW_TIERS_TABLE,
)
from quant_core.shadow.portfolio_lane import PortfolioShadowLaneV2
from quant_core.strategy_contracts import DAY_MS, StrategyContractError, canonical_sha256
from quant_core.strategy_v2 import BarV2, CrossAssetFrameV2
from quant_transport.clock import Sample
from quant_transport.routes import (
    FUNDING,
    INSTRUMENTS,
    INTERVALS,
    KLINES,
    MARK,
    PREMIUM_KLINES,
    TIME,
)
from quant_transport.sqlite_util import SEALED_FINAL_HOLDOUT_APP_ID, SealedHoldoutError

BASE_MS = 1_767_225_600_000  # 2026-01-01T00:00:00Z (strictly < 2026-05-01 UTC Holdout)
MAJORS_3 = ("BTCUSDT", "ETHUSDT", "SOLUSDT")


@contextmanager
def _count_sqlite() -> Iterator[dict[str, int]]:
    stats = {"connects": 0, "commits": 0, "executes": 0, "inserts": 0}
    orig_connect = sqlite3.connect

    class _Cursor(sqlite3.Cursor):
        def execute(self, sql, parameters=()):
            stats["executes"] += 1
            if str(sql).lstrip().upper().startswith("INSERT"):
                stats["inserts"] += 1
            return super().execute(sql, parameters)

        def executemany(self, sql, seq_of_parameters):
            stats["executes"] += 1
            if str(sql).lstrip().upper().startswith("INSERT"):
                stats["inserts"] += 1
            return super().executemany(sql, seq_of_parameters)

    class _Conn(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            stats["executes"] += 1
            if str(sql).lstrip().upper().startswith("INSERT"):
                stats["inserts"] += 1
            return super().execute(sql, parameters)

        def executemany(self, sql, seq_of_parameters):
            stats["executes"] += 1
            if str(sql).lstrip().upper().startswith("INSERT"):
                stats["inserts"] += 1
            return super().executemany(sql, seq_of_parameters)

        def commit(self):
            stats["commits"] += 1
            return super().commit()

        def cursor(self, factory=_Cursor):
            return super().cursor(factory)

    def _wrapped(database, *args, **kwargs):
        stats["connects"] += 1
        if "factory" not in kwargs or kwargs["factory"] is sqlite3.Connection:
            kwargs["factory"] = _Conn
        return orig_connect(database, *args, **kwargs)

    with patch.object(sqlite3, "connect", side_effect=_wrapped):
        yield stats


def _filter_resolver(sym: str, ts_ms: int) -> EffectiveFilterSpec:
    from quant_core.execution_kernel import resolve_effective_filter

    return resolve_effective_filter(sym, ts_ms)


def _write_mock_plugin(directory: Path, strategy_id: str, weight_eth: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    plugin_path = directory / f"{strategy_id.lower()}.py"
    plugin_path.write_text(
        f"""
from decimal import Decimal
from types import MappingProxyType
from quant_core.portfolio_v2 import (
    PORTFOLIO_STATE_SYMBOL,
    CandidateManifestV2,
    PortfolioPluginV2,
    PortfolioTargetDecisionV2,
)
from quant_core.strategy_v2 import CrossAssetFrameV2, StrategyStateV2

class Plugin(PortfolioPluginV2):
    def __init__(self, manifest: CandidateManifestV2) -> None:
        self._manifest = manifest

    @property
    def manifest_v2(self) -> CandidateManifestV2:
        return self._manifest

    def initial_state(self, created_ms: int) -> StrategyStateV2:
        return StrategyStateV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            symbol=PORTFOLIO_STATE_SYMBOL,
            state_version=1,
            updated_ms=created_ms,
            payload=MappingProxyType({{"step": 0, "blob": "x" * 256}}),
        )

    def evaluate_portfolio_v2(self, frame: CrossAssetFrameV2, *, state=None, positions=None, equity_usdt=None, filter_specs=None):
        prior = state or self.initial_state(frame.cycle_ms)
        step = int(prior.payload["step"]) + 1
        next_state = StrategyStateV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            symbol=PORTFOLIO_STATE_SYMBOL,
            state_version=prior.state_version + 1,
            updated_ms=frame.cycle_ms,
            payload=MappingProxyType({{"step": step, "blob": "x" * 256}}),
        )
        eth_px = frame.bars["ETHUSDT"]["1h"][-1].close
        w = Decimal("{weight_eth}") if step % 2 == 1 else Decimal("{weight_eth}") * Decimal("0.5")
        return PortfolioTargetDecisionV2(
            strategy_id=self._manifest.strategy_id,
            strategy_version=self._manifest.strategy_version,
            spec_sha256=self._manifest.spec_sha256,
            decision_ms=frame.cycle_ms,
            target_weights={{"ETHUSDT": w}},
            max_gross_leverage=self._manifest.execution_profile.max_gross_leverage,
            max_leg_leverage=self._manifest.execution_profile.max_leg_leverage,
            catastrophe_stops={{"ETHUSDT": eth_px * Decimal("0.9")}},
            next_state=next_state,
        )
""",
        encoding="utf-8",
    )
    manifest = CandidateManifestV2.build(
        strategy_id=strategy_id,
        strategy_version="1.0.0",
        plugin_module=plugin_path.name,
        plugin_class="Plugin",
        symbols=("ETHUSDT",),
        primary_cadence="1h",
        active_cadence="5m",
        warmup_bars={"1h": 1},
        required_s2_series=REQUIRED_S2_SERIES_WAVE0,
        s2_max_staleness_ms=DEFAULT_S2_MAX_STALENESS_MS,
        parameters={"k": 1},
        execution_profile=ExecutionProfileSpecV2(
            profile_id=f"{strategy_id.lower()}_prof",
            netting_mode="unified_net",
            rounding_mode="ROUND_FLOOR",
            deadband_abs=Decimal("0.01"),
            deadband_rel=Decimal("0.1"),
            max_gross_leverage=Decimal("1.5"),
            max_leg_leverage=Decimal("0.95"),
            min_notional_aware=True,
            step_round_aware=True,
            min_notional_buffer=Decimal("1.02"),
            btc_policy="allow",
        ),
        catastrophe_stop=CatastropheStopSpecV2(
            floor_pct=Decimal("0.10"),
            atr_24h_mult=Decimal("3.0"),
            max_distance_pct=Decimal("0.35"),
        ),
        governance_ceiling="ELIGIBLE_ALLOWED",
        artifact_sha256=compute_file_sha256(plugin_path),
    )
    out = directory / "candidate_manifest.json"
    out.write_text(manifest.to_json() + "\n", encoding="utf-8")
    return out


def _make_frame(cutoff_ms: int, eth_close: Decimal) -> CrossAssetFrameV2:
    bar = BarV2(
        open_ms=cutoff_ms - ONE_HOUR_MS,
        end_ms=cutoff_ms,
        open=eth_close,
        high=eth_close * Decimal("1.01"),
        low=eth_close * Decimal("0.99"),
        close=eth_close,
        volume=Decimal("100"),
        source={"finality": "COMPLETE"},
    )
    pub = canonical_sha256({"cutoff": cutoff_ms, "eth": str(eth_close)})
    return CrossAssetFrameV2(
        generation_id=pub,
        cycle_ms=cutoff_ms + 1000,
        bar_cutoff_ms=cutoff_ms,
        symbols=("ETHUSDT",),
        evidence_lane="SYNTHETIC_DEV",
        source_origin="TEST",
        source_publication_sha256=pub,
        bars={"ETHUSDT": {"1h": (bar,)}},
        availability_mask={"ETHUSDT": {"1h": True}},
        context={},
    )


def _make_hourly_bar(open_ms: int, close: Decimal) -> HourlyFeatureBarV2:
    return HourlyFeatureBarV2(
        open_ms=open_ms,
        end_ms=open_ms + ONE_HOUR_MS,
        open=close,
        high=close * Decimal("1.01"),
        low=close * Decimal("0.99"),
        close=close,
        volume=Decimal("10"),
        quote_volume=close * Decimal("10"),
        taker_buy_volume=Decimal("6"),
        taker_sell_volume=Decimal("4"),
        rv_5m=Decimal("0.0001"),
        up_rv_5m=Decimal("0.00006"),
        dn_rv_5m=Decimal("0.00004"),
        prem_mean=Decimal("0.00005"),
        tradable=True,
        source={"gk_5m": "0.00008", "finality": "COMPLETE"},
    )


# ---------------------------------------------------------------------------
# 1. Shadow Lane: pure stdlib, coalesced tx, rollback, retention & triggers
# ---------------------------------------------------------------------------


def test_shadow_package_pure_stdlib_invariant() -> None:
    shadow_dir = (
        Path(__file__).resolve().parents[2]
        / "packages/quant_core/src/quant_core/shadow"
    )
    for py_file in shadow_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("quant_research"), py_file
                    assert alias.name.split(".")[0] in (
                        "__future__",
                        "collections",
                        "contextlib",
                        "dataclasses",
                        "decimal",
                        "json",
                        "os",
                        "pathlib",
                        "sqlite3",
                        "types",
                        "typing",
                        "quant_core",
                        "quant_transport",
                    ), (py_file, alias.name)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                assert not node.module.startswith("quant_research"), py_file


def test_shadow_lane_coalesced_cycle_restart_rollback_and_perms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loader = ManifestLoader()
    p1 = loader.load(_write_mock_plugin(tmp_path / "m1", "SLICE1C_A", "0.25"))
    p2 = loader.load(_write_mock_plugin(tmp_path / "m2", "SLICE1C_B", "0.40"))
    db_path = tmp_path / "scorecard.sqlite"

    lane = PortfolioShadowLaneV2(
        db_path,
        capital_tiers_usdt=(Decimal("500"), Decimal("2000")),
        filter_resolver=_filter_resolver,
        retention_days=None,
    )
    lane.register(p1)
    lane.register(p2)

    # 1. File permissions (0600) and DELETE journal mode preserved.
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    with sqlite3.connect(db_path) as con:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"

    # 2. Single SQLite connect & commit across BOTH plugins in one run_cycle!
    with _count_sqlite() as sql_stats:
        recs1 = lane.run_cycle(_make_frame(BASE_MS + ONE_HOUR_MS, Decimal("2500")))
    assert len(recs1) == 2
    assert sql_stats["connects"] == 1
    assert sql_stats["commits"] == 1

    # 3. Tier rows do NOT duplicate signal state_json; SIGNAL row retains full JSON.
    with sqlite3.connect(db_path) as con:
        rows = con.execute(
            f"SELECT tier_key, state_json FROM {PORTFOLIO_SHADOW_STATE_TABLE}"
        ).fetchall()
    by_key = dict(rows)
    assert by_key["SIGNAL"]
    for tier_key, sjson in by_key.items():
        if tier_key != "SIGNAL":
            assert sjson == ""

    # 4. Mid-cycle failure on plugin 2 rolls back BOTH plugins atomically and evicts caches.
    orig_reb = PortfolioRebalancer.rebalance_decision
    calls = [0]

    def _boom_on_p2(self_reb, *args, **kwargs):
        calls[0] += 1
        if calls[0] == 3:  # plugin 2, tier 500
            raise RuntimeError("injected plugin2 failure")
        return orig_reb(self_reb, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(PortfolioRebalancer, "rebalance_decision", _boom_on_p2)
        with pytest.raises(RuntimeError, match="injected plugin2 failure"):
            lane.run_cycle(_make_frame(BASE_MS + 2 * ONE_HOUR_MS, Decimal("2550")))
    assert len(lane.list_portfolio_cycles(limit=20)) == 2  # only cycle 1 committed
    assert lane._tier_rebalancers == {}
    assert lane._persisted_ledger_sig == {}

    # 5. Restart restores full state + ledger cleanly and continues deterministically.
    restarted = PortfolioShadowLaneV2(
        db_path,
        capital_tiers_usdt=(Decimal("500"), Decimal("2000")),
        filter_resolver=_filter_resolver,
        retention_days=None,
    )
    restarted.register(p1)
    restarted.register(p2)
    recs2 = restarted.run_cycle(_make_frame(BASE_MS + 2 * ONE_HOUR_MS, Decimal("2550")))
    recs3 = restarted.run_cycle(_make_frame(BASE_MS + 3 * ONE_HOUR_MS, Decimal("2600")))
    assert len(recs2) == 2 and len(recs3) == 2
    assert len(restarted.list_portfolio_cycles(limit=20)) == 6
    # Verify non-zero ledger restored after another restart.
    with sqlite3.connect(db_path) as con:
        ledgers = con.execute(
            f"SELECT tier_key, ledger_jsonl FROM {PORTFOLIO_SHADOW_STATE_TABLE} WHERE tier_key != 'SIGNAL'"
        ).fetchall()
    assert all(txt and len(txt) > 0 for _, txt in ledgers)


def test_shadow_lane_retention_pruning_and_trigger_preservation(tmp_path: Path) -> None:
    loader = ManifestLoader()
    p1 = loader.load(_write_mock_plugin(tmp_path / "mp", "SLICE1C_PRUNE", "0.25"))
    db_path = tmp_path / "prune_scorecard.sqlite"

    lane = PortfolioShadowLaneV2(
        db_path,
        capital_tiers_usdt=(Decimal("500"), Decimal("2000")),
        filter_resolver=_filter_resolver,
        retention_days=None,
    )
    lane.register(p1)
    for d in range(6):
        lane.run_cycle(_make_frame(BASE_MS + (d + 1) * DAY_MS, Decimal("2500") + d))
    assert len(lane.list_portfolio_cycles(limit=20)) == 6
    assert len(lane.list_tier_snapshots(limit=50)) == 12

    # Prune strictly before day 5 -> days 1..4 deleted, days 5..6 retained.
    cutoff_ms = BASE_MS + 5 * DAY_MS + 1000
    counts = lane.prune_before(cutoff_ms)
    assert counts["tiers"] == 8
    assert counts["cycles"] == 4
    assert len(lane.list_portfolio_cycles(limit=20)) == 2
    assert len(lane.list_tier_snapshots(limit=50)) == 4

    # Immutable delete triggers MUST remain active after prune_before!
    with sqlite3.connect(db_path) as con:
        with pytest.raises(sqlite3.DatabaseError, match="IMMUTABLE_SHADOW_OBSERVATION"):
            con.execute(f"DELETE FROM {PORTFOLIO_SHADOW_CYCLES_TABLE}")
        with pytest.raises(sqlite3.DatabaseError, match="IMMUTABLE_SHADOW_OBSERVATION"):
            con.execute(f"DELETE FROM {PORTFOLIO_SHADOW_TIERS_TABLE}")

    # Prune with cutoff far in the future MUST still preserve latest cycle & tier snapshot!
    far_future = BASE_MS + 365 * DAY_MS
    counts2 = lane.prune_before(far_future)
    assert counts2["tiers"] == 2
    assert counts2["cycles"] == 1
    remaining_cycles = lane.list_portfolio_cycles(limit=20)
    remaining_tiers = lane.list_tier_snapshots(limit=50)
    assert len(remaining_cycles) == 1
    assert len(remaining_tiers) == 2
    assert remaining_cycles[0].cycle_ms == BASE_MS + 6 * DAY_MS + 1000

    # Suppressed table is also pruned cleanly when older than cutoff.
    with sqlite3.connect(db_path) as con:
        con.execute(
            f"""INSERT INTO {PORTFOLIO_SHADOW_SUPPRESSED_TABLE}
                VALUES ('ev1','SLICE1C_PRUNE','1.0.0','{'a'*64}','500',?,?, 'ETHUSDT',
                        '0.1','0.01','0','10','0','20','1.02','MIN_NOTIONAL','SKIP')""",
            (BASE_MS + DAY_MS, (BASE_MS + DAY_MS) // DAY_MS),
        )
        con.commit()
    sup_counts = lane.prune_before(far_future)
    assert sup_counts["suppressed"] == 1

    # max_snapshot_rows auto-pruning caps rows per (strategy, tier).
    db2 = tmp_path / "auto_prune.sqlite"
    auto_lane = PortfolioShadowLaneV2(
        db2,
        capital_tiers_usdt=(Decimal("500"),),
        filter_resolver=_filter_resolver,
        retention_days=30,
        max_snapshot_rows=2,
    )
    auto_lane.register(p1)
    for h in range(5):
        auto_lane.run_cycle(_make_frame(BASE_MS + (h + 1) * ONE_HOUR_MS, Decimal("2500") + h))
    assert len(auto_lane.list_tier_snapshots(limit=20)) == 2
    assert len(auto_lane.list_portfolio_cycles(limit=20)) == 2


# ---------------------------------------------------------------------------
# 2. Feed V2: batch store parity, build_slot conn reduction, Holdout & parsers
# ---------------------------------------------------------------------------


def test_feed_cache_batch_parity_perms_and_holdout_guard(tmp_path: Path) -> None:
    db_single = tmp_path / "single.sqlite"
    db_batch = tmp_path / "batch.sqlite"
    cs = HourlyFeatureCacheV2(db_single)
    cb = HourlyFeatureCacheV2(db_batch)

    assert stat.S_IMODE(db_batch.stat().st_mode) == 0o600
    assert cb.journal_mode() == "delete"

    bars_by_sym = {
        sym: [_make_hourly_bar(BASE_MS + h * ONE_HOUR_MS, Decimal("100") + h) for h in range(4)]
        for sym in MAJORS_3
    }
    for sym, bars in bars_by_sym.items():
        cs.upsert_bars(sym, bars)
    with _count_sqlite() as sql_stats:
        written = cb.upsert_bars_batch(bars_by_sym)
    assert written == 12
    assert sql_stats["connects"] == 1
    assert sql_stats["commits"] == 1

    cutoff = BASE_MS + 4 * ONE_HOUR_MS
    with _count_sqlite() as load_stats:
        loaded_batch = cb.load_range_batch((*MAJORS_3, "BNBUSDT"), BASE_MS, cutoff)
    assert load_stats["connects"] == 1
    assert loaded_batch["BNBUSDT"] == {}
    for sym in MAJORS_3:
        assert loaded_batch[sym] == cs.load_range(sym, BASE_MS, cutoff)

    # Pre-open Sealed Holdout guard remains enforced.
    sealed = tmp_path / "sealed.sqlite"
    con = sqlite3.connect(sealed)
    con.execute(f"PRAGMA application_id={SEALED_FINAL_HOLDOUT_APP_ID}")
    con.execute("CREATE TABLE t (x INTEGER)")
    con.commit()
    con.close()
    with pytest.raises(SealedHoldoutError):
        HourlyFeatureCacheV2(sealed)


def test_market_feed_v2_build_slot_connection_reduction(tmp_path: Path) -> None:
    slot0 = BASE_MS + 24 * ONE_HOUR_MS
    exchange_info = build_offline_exchange_info_fixtures()["standard_core3_proxy"]
    for row in exchange_info["symbols"]:
        row["status"] = "TRADING"
    clock_ref = {"ms": slot0}

    def handler(request: httpx.Request) -> httpx.Response:
        cur = clock_ref["ms"]
        path = request.url.path
        params = dict(request.url.params)
        if path == TIME:
            return httpx.Response(200, json={"serverTime": cur + 5000})
        if path == INSTRUMENTS:
            return httpx.Response(200, json=exchange_info)
        if path == MARK:
            return httpx.Response(
                200,
                json={"symbol": params["symbol"], "markPrice": "100", "time": cur + 5000},
            )
        if path == FUNDING:
            return httpx.Response(200, json=[])
        if path == KLINES:
            width = INTERVALS[params["interval"]]
            s, e = int(params["startTime"]), int(params["endTime"])
            rows = [
                [o, "100", "101", "99", "100", "10", o + width - 1, "1000", 10, "6", "600", "0"]
                for o in range(s, e + 1, width)
            ]
            return httpx.Response(200, json=rows)
        if path == PREMIUM_KLINES:
            width = INTERVALS[params["interval"]]
            s, e = int(params["startTime"]), int(params["endTime"])
            rows = [
                [o, "0.0001", "0.0001", "0.0001", "0.0001", "0", o + width - 1, "0", 0, "0", "0", "0"]
                for o in range(s, e + 1, width)
            ]
            return httpx.Response(200, json=rows)
        return httpx.Response(404)

    feed = MarketFeedV2(
        state_root=tmp_path / "feed",
        symbols=MAJORS_3,
        warmup_hours=12,
        warmup_5m=12,
        premium_interval="5m",
        replay_dev_mode=True,
        transport=httpx.MockTransport(handler),
        clock=lambda: clock_ref["ms"] + 5000,
        sampler=lambda: Sample(clock_ref["ms"] + 5000, 1_000_000 + (clock_ref["ms"] - slot0)),
        sleep=lambda _: None,
    )
    with feed.client:
        feed.ensure_filters()
        # Holdout boundary guard fires before any network call.
        with pytest.raises(HoldoutWarmupLocked):
            feed.check_holdout_warmup_boundary(1_777_593_600_000)

        # Cold slot: 1 RO batch read + 1 RW batch write/prune/verify = 2 connects, 1 commit!
        with _count_sqlite() as cold_sql:
            vt0 = feed.sync_venue_time()
            feed.build_slot(slot0, latest=False, include_5m=False, fetch_funding=False, venue_time=vt0)
        assert cold_sql["connects"] == 2
        assert cold_sql["commits"] == 1

        # Warm slot (all cache hits): 1 RO connect, 0 commits!
        with _count_sqlite() as warm_sql:
            feed.build_slot(slot0, latest=False, include_5m=False, fetch_funding=False, venue_time=vt0)
        assert warm_sql["connects"] == 1
        assert warm_sql["commits"] == 0

        # Incremental slot (1 new hour x 3 symbols): 2 connects, 1 commit (down from 15/6)!
        slot1 = slot0 + ONE_HOUR_MS
        clock_ref["ms"] = slot1
        with _count_sqlite() as inc_sql:
            vt1 = feed.sync_venue_time()
            feed.build_slot(slot1, latest=False, include_5m=False, fetch_funding=False, venue_time=vt1)
        assert inc_sql["connects"] == 2
        assert inc_sql["commits"] == 1


def test_feed_parsers_and_features_decimal_fast_path_parity() -> None:
    assert _parse_binance_decimal(Decimal("0.00"), "x", nonnegative=True) == Decimal("0")
    assert _parse_binance_decimal(Decimal("-0.00"), "x", nonnegative=True) == Decimal("0")
    with pytest.raises(StrategyContractError, match="BINARY_FLOAT_FORBIDDEN"):
        _parse_binance_decimal(1.23, "x", positive=True)
    with pytest.raises(StrategyContractError, match="BOOLEAN_AS_DECIMAL"):
        _parse_binance_decimal(True, "x", positive=True)
    with pytest.raises(ValueError, match="INVALID_TAKER_VOLUME_IDENTITY"):
        validate_taker_volume_identity("10", "11")

    raw_rows = [
        [
            BASE_MS + i * FIVE_MIN_MS,
            "100",
            "102",
            "99",
            str(Decimal("100") + Decimal(i) * Decimal("0.1")),
            "10",
            BASE_MS + (i + 1) * FIVE_MIN_MS - 1,
            "1000",
            5,
            "6",
            "600",
            "0",
        ]
        for i in range(12)
    ]
    parsed = [
        parse_binance_kline_row(r, width_ms=FIVE_MIN_MS, cutoff_ms=BASE_MS + ONE_HOUR_MS)
        for r in raw_rows
    ]
    assert all(p is not None for p in parsed)
    rv, up_rv, dn_rv = compute_hourly_rv_semivariance(
        parsed,  # type: ignore[arg-type]
        hour_open_ms=BASE_MS,
        hour_end_ms=BASE_MS + ONE_HOUR_MS,
        prev_5m_close=Decimal("99.9"),
    )
    assert rv == up_rv + dn_rv and rv > 0
    gk = compute_hourly_gk_variance(
        parsed,  # type: ignore[arg-type]
        hour_open_ms=BASE_MS,
        hour_end_ms=BASE_MS + ONE_HOUR_MS,
    )
    assert gk > 0


# ---------------------------------------------------------------------------
# 3. ExecutionStore.sync_ledger: incremental cursor + fallback safety
# ---------------------------------------------------------------------------


def _append_sample_events(ledger: ExecutionEventLedger, idx: int) -> None:
    ms = BASE_MS + idx * 1000
    ns = ms * 1_000_000
    iid = f"int-{idx}"
    cid = f"cid-{idx}"
    ledger.append_intent(
        IntentEvent(
            run_id="run-slice1c",
            strategy_hash="a" * 64,
            config_hash="b" * 64,
            signal_id=f"sig-{idx}",
            pair_id=f"pair-{idx}",
            parent_intent_id=None,
            intent_id=iid,
            sink="SHADOW_SIM",
            symbol="ETHUSDT",
            side=1,
            intent_kind="ENTRY",
            origin_ms=ms,
            decision_ns=ns,
            feature_asof_ms=ms,
            decision_bid=Decimal("2499.5"),
            decision_ask=Decimal("2500.5"),
            decision_mid=Decimal("2500"),
            decision_mark=Decimal("2500"),
            pre_nav=Decimal("5000"),
            requested_risk=Decimal("0.01"),
            granted_risk=Decimal("0.01"),
            raw_qty=Decimal("0.2"),
            rounded_qty=Decimal("0.2"),
            expected_notional=Decimal("500"),
            stop_px=Decimal("2400"),
            order_type="MARKET",
            tif="IOC",
            reduce_only=False,
            filter_version="v1",
            term_basis="PRE_FILL",
            admission_status="ACCEPTED",
            reject_code=None,
        )
    )
    ledger.append_order(
        OrderEvent(
            event_id=f"ord-{idx}",
            intent_id=iid,
            client_order_id=cid,
            child_seq=0,
            event_seq=1,
            event_type="SUBMIT",
            order_state="NEW",
            local_monotonic_ns=ns,
            local_utc_ns=ns,
            exchange_event_ns=ns,
            submit_ns=ns,
            ack_ns=None,
            cancel_request_ns=None,
            cancel_ack_ns=None,
            order_px=Decimal("2500"),
            original_qty=Decimal("0.2"),
            remaining_qty=Decimal("0.2"),
            cumulative_filled_qty=Decimal("0"),
            post_only=False,
            reduce_only=False,
            ttl_ms=None,
            fallback_reason=None,
            retry_count=0,
            clock_uncertainty_ms=Decimal("1"),
            connection_epoch=1,
        )
    )
    ledger.append_fill(
        FillEvent(
            fill_id=f"fill-{idx}",
            intent_id=iid,
            client_order_id=cid,
            pair_id=f"pair-{idx}",
            fill_ns=ns + 10,
            fill_px=Decimal("2500"),
            fill_qty=Decimal("0.2"),
            aggressor_side=1,
            liquidity_role="TAKER",
            fee_amount=Decimal("0.2"),
            fee_asset="USDT",
            fee_usdt=Decimal("0.2"),
            arrival_mid=Decimal("2500"),
            pre_fill_mid=Decimal("2500"),
            bid_px=Decimal("2499.5"),
            ask_px=Decimal("2500.5"),
            bid_depth=Decimal("10"),
            ask_depth=Decimal("10"),
            reference_px=Decimal("2500"),
            shadow_fill_px=Decimal("2500"),
            slippage_bps=Decimal("1"),
            protective_gap_bps=Decimal("0"),
            remaining_position_qty=Decimal("0.2"),
            protection_covered_qty=Decimal("0.2"),
        )
    )
    ledger.append_markout(
        MarkoutEvent(
            fill_id=f"fill-{idx}",
            horizon_ms=60_000,
            target_ns=ns + 60_000_000_000,
            observation_ns=ns + 60_000_000_000,
            mid_px=Decimal("2501"),
            mark_px=Decimal("2501"),
            signed_markout_bps=Decimal("4"),
            adverse_selection_bps=Decimal("0"),
            source="SIM",
            observation_age_ms=0,
            valid=True,
        )
    )
    ledger.append_funding(
        FundingEvent(
            settlement_id=f"fund-{idx}",
            symbol="ETHUSDT",
            settlement_ns=ns + 20,
            signed_position_qty=Decimal("0.2"),
            funding_rate=Decimal("0.0001"),
            mark_px=Decimal("2500"),
            mark_available_ns=ns + 10,
            expected_funding=Decimal("0.01"),
            observed_funding=Decimal("0.01"),
            funding_delta=Decimal("0"),
        )
    )
    ledger.append_reconciliation(
        ReconciliationEvent(
            reconcile_id=f"rec-{idx}",
            checkpoint_ns=ns + 30,
            connection_epoch=1,
            local_state_hash="c" * 64,
            observed_state_hash="c" * 64,
            position_diff_qty=Decimal("0"),
            open_order_diff_count=0,
            cash_diff=Decimal("0"),
            fee_diff=Decimal("0"),
            protection_diff_qty=Decimal("0"),
            severity="INFO",
            action="NONE",
            resolved=True,
            resolution_ns=ns + 30,
        )
    )
    ledger.append_risk_state(
        RiskStateEvent(
            event_id=f"rsk-{idx}",
            event_ns=ns + 40,
            event_kind="LOCK_CLEARED",
            lock_name=None,
            reason="ok",
        )
    )


def test_execution_store_incremental_sync_and_fallbacks(tmp_path: Path) -> None:
    db_inc = tmp_path / "inc.sqlite"
    db_ref = tmp_path / "ref.sqlite"
    store_inc = ExecutionStore(db_inc)
    store_ref = ExecutionStore(db_ref)

    jpath = tmp_path / "ledger.jsonl"
    jpath.write_text('{"seq":0}\n', encoding="utf-8")
    ledger = ExecutionEventLedger(jsonl_path=jpath)
    _append_sample_events(ledger, 1)

    with store_inc.write() as db:
        store_inc.sync_ledger(ledger, db=db)

    # No-op sync: ZERO INSERT SQL statements!
    with _count_sqlite() as noop_sql, store_inc.write() as db:
        store_inc.sync_ledger(ledger, db=db)
    assert noop_sql["inserts"] == 0

    # Append batch 2: only delta inserts (7 table rows + 7 replay_log rows = 14 -> 11 execs w/ executemany).
    _append_sample_events(ledger, 2)
    with _count_sqlite() as delta_sql, store_inc.write() as db:
        store_inc.sync_ledger(ledger, db=db)
    # 4 direct replay_log inserts + 7 table inserts + 1 executemany timeline = 12 insert calls
    assert delta_sql["inserts"] == 12

    # Full parity vs fresh store.
    with store_ref.write() as db:
        store_ref.sync_ledger(ledger, db=db)
    assert store_inc.load_ledger().processing_streams == store_ref.load_ledger().processing_streams
    assert len(store_inc.load_ledger().fill_events) == 2
    assert len(store_inc.load_ledger().intent_events) == 2

    # Fallback 1: rollback after sync_ledger is automatically detected via db_wm!
    _append_sample_events(ledger, 3)
    with pytest.raises(RuntimeError, match="abort tx"), store_inc.write() as db:
        store_inc.sync_ledger(ledger, db=db)
        raise RuntimeError("abort tx")
    assert len(store_inc.load_ledger().fill_events) == 2
    # Next sync recovers cleanly and writes event 3.
    with store_inc.write() as db:
        store_inc.sync_ledger(ledger, db=db)
    assert len(store_inc.load_ledger().fill_events) == 3

    # Fallback 2: external JSONL truncation triggers full scan without error.
    jpath.write_text("", encoding="utf-8")
    with _count_sqlite() as trunc_sql, store_inc.write() as db:
        store_inc.sync_ledger(ledger, db=db)
    assert trunc_sql["inserts"] > 0

    # Fallback 3: JSONL replacement (new inode) triggers full scan without error.
    alt = tmp_path / "ledger_new.jsonl"
    alt.write_text('{"seq":1}\n{"seq":2}\n', encoding="utf-8")
    os.replace(alt, jpath)
    with _count_sqlite() as replace_sql, store_inc.write() as db:
        store_inc.sync_ledger(ledger, db=db)
    assert replace_sql["inserts"] > 0

    # Fallback 4: missing trailing newline (partial line) triggers full scan.
    jpath.write_text('{"seq":1}\n{"seq":2}\n{"partial', encoding="utf-8")
    with _count_sqlite() as partial_sql, store_inc.write() as db:
        store_inc.sync_ledger(ledger, db=db)
    assert partial_sql["inserts"] > 0

    # Fallback 5: swapped/fresh ledger object produces exact parity.
    fresh_ledger = ExecutionEventLedger()
    _append_sample_events(fresh_ledger, 9)
    with store_inc.write() as db:
        store_inc.sync_ledger(fresh_ledger, db=db)
    assert any(f.fill_id == "fill-9" for f in store_inc.load_ledger().fill_events)

    # Confirm DB remains valid JSON-identical with DELETE journal mode & 0600 perms.
    assert stat.S_IMODE(db_inc.stat().st_mode) == 0o600
    with sqlite3.connect(db_inc) as con:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        raw = con.execute("SELECT payload_json FROM fill_events WHERE fill_id='fill-2'").fetchone()[0]
    assert json.loads(raw)["fill_id"] == "fill-2"


def test_execution_store_detects_matching_tail_swapped_ledger_and_same_inode_regrow(
    tmp_path: Path,
) -> None:
    """Astra Stage 4A Finding 2 regression: different prefix with identical tail IDs must not skip."""
    # Case A: Distinct in-memory ledgers [1, 3] then [2, 3, 4] share tail ID "fill-3" at offset 2.
    first = ExecutionEventLedger()
    other = ExecutionEventLedger()
    for idx in (1, 3):
        _append_sample_events(first, idx)
    for idx in (2, 3, 4):
        _append_sample_events(other, idx)

    inc = ExecutionStore(tmp_path / "swap_inc.sqlite")
    full = ExecutionStore(tmp_path / "swap_full.sqlite")
    inc.sync_ledger(first)
    full.sync_ledger(first)
    inc.sync_ledger(other)
    ExecutionStore(full.path).sync_ledger(other)

    def _fill_ids(store: ExecutionStore) -> list[str]:
        with sqlite3.connect(store.path) as con:
            return [r[0] for r in con.execute("SELECT fill_id FROM fill_events ORDER BY fill_id")]

    assert _fill_ids(inc) == _fill_ids(full) == ["fill-1", "fill-2", "fill-3", "fill-4"]

    # Case B: Same JSONL inode truncated and regrown with [2, 3, 4] (larger size, matching tail IDs).
    store_regrow = ExecutionStore(tmp_path / "regrow.sqlite")
    jpath = tmp_path / "same_inode.jsonl"
    jpath.write_bytes(b"")
    orig_inode = jpath.stat().st_ino
    for batch in ((1, 3), (2, 3, 4)):
        jpath.write_bytes(b"")
        led = ExecutionEventLedger(jsonl_path=jpath)
        for idx in batch:
            _append_sample_events(led, idx)
        assert jpath.stat().st_ino == orig_inode
        reread = ExecutionEventLedger.from_jsonl(jpath)
        store_regrow.sync_ledger(reread)
    assert _fill_ids(store_regrow) == ["fill-1", "fill-2", "fill-3", "fill-4"]
    with sqlite3.connect(store_regrow.path) as con:
        replay_fills = [
            r[0]
            for r in con.execute(
                "SELECT record_id FROM ledger_replay_log WHERE table_name='fill_events' ORDER BY record_id"
            )
        ]
    assert replay_fills == ["fill-1", "fill-2", "fill-3", "fill-4"]


def test_execution_store_rollback_with_interposed_equal_size_commit_never_skips_fill(
    tmp_path: Path,
) -> None:
    """Astra Stage 4A R2 Finding 2 regression: cursor must not advance before commit."""
    db_path = tmp_path / "rollback_interposed.sqlite"
    store = ExecutionStore(db_path)
    led = ExecutionEventLedger()
    _append_sample_events(led, 1)
    store.sync_ledger(led)

    # Append batch 2, sync inside write(), then abort before commit.
    _append_sample_events(led, 2)
    with pytest.raises(RuntimeError, match="abort"), store.write() as db:
        store.sync_ledger(led, db=db)
        raise RuntimeError("abort")

    # A second store commits an equal-size batch 3 (restoring identical row count & max seq).
    other = ExecutionEventLedger()
    _append_sample_events(other, 3)
    ExecutionStore(db_path).sync_ledger(other)

    # Retrying original ledger on original store MUST persist fill-2 alongside fill-1 & fill-3.
    with _count_sqlite() as retry_sql, store.write() as db:
        store.sync_ledger(led, db=db)
    assert retry_sql["inserts"] > 0
    with sqlite3.connect(db_path) as con:
        stored_fills = [r[0] for r in con.execute("SELECT fill_id FROM fill_events ORDER BY fill_id")]
        replay_fills = [
            r[0]
            for r in con.execute(
                "SELECT record_id FROM ledger_replay_log WHERE table_name='fill_events' ORDER BY record_id"
            )
        ]
    assert stored_fills == ["fill-1", "fill-2", "fill-3"]
    assert replay_fills == ["fill-1", "fill-2", "fill-3"]


def test_execution_store_detects_delayed_same_tick_same_size_jsonl_overwrite(
    tmp_path: Path,
) -> None:
    """Astra Stage 4A R3 F5 regression: racy-captured digest must revalidate even after >50ms."""
    import hashlib
    import time

    jpath = tmp_path / "delayed_same_tick.jsonl"
    store = ExecutionStore(tmp_path / "delayed_same_tick.sqlite")
    led = ExecutionEventLedger(jsonl_path=jpath)
    _append_sample_events(led, 1)
    _append_sample_events(led, 2)
    store.sync_ledger(led)

    orig = jpath.read_bytes()
    altered = orig.replace(b"fill-1", b"fill-9")
    assert altered != orig and len(altered) == len(orig)

    # Capture a fresh digest inside the same timestamp tick, overwrite same-size bytes in-place
    # during that same tick, then wait >65 ms before re-syncing.
    same_tick = False
    for _ in range(100):
        jpath.write_bytes(orig)
        with store.write() as db:
            store.sync_ledger(led, db=db)
        st_before = jpath.stat()
        with jpath.open("r+b") as fh:
            fh.write(altered)
        st_after = jpath.stat()
        if (st_before.st_mtime_ns, st_before.st_ctime_ns) == (
            st_after.st_mtime_ns,
            st_after.st_ctime_ns,
        ):
            same_tick = True
            break
    assert same_tick, "failed to observe same-tick overwrite"

    time.sleep(0.065)
    with _count_sqlite() as delayed_sql, store.write() as db:
        store.sync_ledger(led, db=db)
    assert delayed_sql["inserts"] > 0
    assert store._sync_cursor is not None
    assert store._sync_cursor["jsonl_state"][-1] == hashlib.sha256(altered).digest()
    assert store._sync_cursor["jsonl_stat_trusted"] is True

    # Subsequent unchanged sync (now stat_trusted=True) stays a zero-insert no-op.
    with _count_sqlite() as noop_sql, store.write() as db:
        store.sync_ledger(led, db=db)
    assert noop_sql["inserts"] == 0
