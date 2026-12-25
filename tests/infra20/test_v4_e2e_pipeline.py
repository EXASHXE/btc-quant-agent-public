"""Full offline End-to-End Integration Test for ABI-V4 Track 2 Cross-Seam Pipeline.

Chains EVERY real Wave-1 + Seam-Fix module with ZERO mocks of core math:
  MarketFeedV2 (5m/1h/premium/S2/venue_rules)
    -> CrossAssetFrameV2 (gk_5m, rv_5m, up_rv_5m, dn_rv_5m, prem_mean, verified S2SnapshotV2)
    -> ManifestLoader (SHA-256 verified)
    -> REAL SP2PortfolioPlugin (DEF-3M & BAL-3M)
    -> PortfolioRebalancer ($500 live-sim, ROUND_FLOOR, 1.02 buffer, Catastrophe Algo-SL, frozen ExecutionSafetyEngine)
     + PortfolioShadowLaneV2 ($5,000 / $2,000 / $1,000 / $500)
    -> FastAPI GET /v1/attribution + GET /v1/ops + GET /v1/execution
    -> Verified apps/terminal/src/adapters/apiAdapter.ts payload contract.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient
from quant_api.app import create_app
from quant_api.config import Config
from quant_api.execution_worker import ExecutionWorker
from quant_api.exogenous_feed import (
    DEFILLAMA_STABLECOIN_URL,
    FARSIDE_BTC_ETF_URL,
    YAHOO_CHART_BASE_URL,
)
from quant_api.market_feed_v2 import (
    FIVE_MIN_MS,
    ONE_HOUR_MS,
    MarketFeedV2,
)
from quant_api.pilot1 import ACTIVE_MANIFESTS_RELPATH, PilotRuntime

from quant_core.execution_kernel import (
    ZERO,
    AccountState,
)
from quant_core.execution_kernel.filters import build_offline_exchange_info_fixtures
from quant_core.manifest_loader import (
    ACTIVE_MANIFESTS_SCHEMA,
    ManifestLoader,
    compute_file_sha256,
)
from quant_core.plugins.sp2_portfolio_core import (
    DEFAULT_CATASTROPHE_STOP_V4,
    MAJORS_3,
    build_preset_parameters,
    compute_gk_from_ohlc,
)
from quant_core.portfolio_v2 import (
    DEFAULT_S2_MAX_STALENESS_MS,
    EXOGENOUS_S2_CONTEXT_KEY,
    PORTFOLIO_STATE_SYMBOL,
    REQUIRED_S2_SERIES_WAVE0,
    CandidateManifestV2,
    ExecutionProfileSpecV2,
    HourlyFeatureBarV2,
    S2SnapshotV2,
)
from quant_core.strategy_v2 import DECIMAL_STR_RE
from quant_transport.clock import Sample
from quant_transport.routes import (
    FUNDING,
    HOST,
    INSTRUMENTS,
    INTERVALS,
    KLINES,
    MARK,
    PREMIUM_KLINES,
    TIME,
)

TERMINAL_DECIMAL_RE = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?$")

# Strictly inside DEV domain (< 2026-05-01 UTC): 2026-01-01T00:00:00Z
DEV_ORIGIN_MS = 1_767_225_600_000
WARMUP_HOURS = 192  # >= 168h signal warmup so real SP2PortfolioPlugin emits active weights!
SLOT_0_MS = DEV_ORIGIN_MS + WARMUP_HOURS * ONE_HOUR_MS

_REAL_SP2_PLUGIN_WRAPPER = '''"""Real ABI-V4 SP2PortfolioPlugin wrapper artifact (pure stdlib + quant_core)."""
from __future__ import annotations

from quant_core.plugins.sp2_portfolio_plugin import SP2PortfolioPlugin
from quant_core.portfolio_v2 import CandidateManifestV2


class PortfolioPlugin(SP2PortfolioPlugin):
    def __init__(self, manifest: CandidateManifestV2) -> None:
        super().__init__(manifest)
'''


def _assert_no_floats(value: Any, path: str = "root") -> None:
    assert not isinstance(value, float), f"Binary float forbidden at {path}: {value!r}"
    if isinstance(value, dict):
        for k, v in value.items():
            _assert_no_floats(v, f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _assert_no_floats(item, f"{path}[{idx}]")


def _utc_ms(year: int, month: int, day: int, hour: int = 0) -> int:
    return int(datetime(year, month, day, hour, 0, tzinfo=UTC).timestamp()) * 1000


@dataclass
class _FakeClock:
    wall_ms: int
    mono_ms: int = 20_000_000

    def now(self) -> int:
        return self.wall_ms

    def sample(self) -> Sample:
        s = Sample(self.wall_ms, self.mono_ms)
        self.wall_ms += 2
        self.mono_ms += 2
        return s

    def advance_to(self, target_wall_ms: int) -> None:
        delta = max(0, target_wall_ms - self.wall_ms)
        self.wall_ms += delta
        self.mono_ms += delta


def _regime_5m_ohlc(symbol: str, open_ms: int) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Deterministic 3-phase 5m series (baseline -> quiet squeeze -> upward breakout).

    Designed so REAL SP2PortfolioPlugin (PK_B1_SYSA1_N301 & PK_B1_S2503_VETO)
    triggers genuine non-zero weights on BTCUSDT, ETHUSDT, SOLUSDT:
      - Hours 0..131: moderate 5m volatility (builds baseline 168h rv & gk)
      - Hours 132..171: quiet consolidation (drives rv12_pmin48 < 0.78 and gk12_pmin48 < 0.78)
      - Hours 172..210: clean upward breakout with expanding 5m range (rv_term_12 > 1.15,
        gk_term_12 > 1.10, ret12 > 0, er12 >= 0.42, clv12 >= 0.50).
    """
    base = {
        "BTCUSDT": Decimal("100000"),
        "ETHUSDT": Decimal("3000"),
        "SOLUSDT": Decimal("150"),
    }[symbol]
    step_idx = (open_ms - (DEV_ORIGIN_MS - FIVE_MIN_MS)) // FIVE_MIN_MS
    hour_idx = (open_ms - DEV_ORIGIN_MS) // ONE_HOUR_MS

    def _close_at(s_idx: int) -> Decimal:
        h_i = (s_idx - 1) // 12
        sub = (s_idx - 1) % 12
        if h_i < 132:
            # Moderate oscillating baseline (~0.10% 5m moves, gentle +0.02%/hr drift)
            osc = Decimal("0.0006") if (s_idx % 2 == 0) else Decimal("-0.0006")
            drift = Decimal("0.0002") * Decimal(max(h_i, 0))
            return (base * (Decimal("1") + drift + osc)).quantize(Decimal("0.01"))
        base_132 = base * (Decimal("1") + Decimal("0.0002") * Decimal(132))
        if h_i < 172:
            # Quiet volatility squeeze: tiny 0.01% ripple -> rv_term_12 & gk_term_12 << 0.78
            osc = Decimal("0.0001") if (s_idx % 2 == 0) else Decimal("-0.0001")
            return (base_132 * (Decimal("1") + osc)).quantize(Decimal("0.01"))
        # Clean upward breakout: +0.16% per 5m bar (+1.9%/hr) -> rv_term_12 > 1.15,
        # gk_term_12 > 1.10, ret12 > 0, er12 = 1.0 >= 0.42, clv12 >= 0.50!
        breakout_steps = (h_i - 172) * 12 + sub + 1
        gain = Decimal("0.0016") * Decimal(breakout_steps)
        return (base_132 * (Decimal("1") + gain)).quantize(Decimal("0.01"))

    o = _close_at(step_idx - 1) if step_idx > 0 else base
    c = _close_at(step_idx)
    if hour_idx < 132:
        wick = (base * Decimal("0.0010")).quantize(Decimal("0.01"))
    elif hour_idx < 172:
        wick = (base * Decimal("0.00015")).quantize(Decimal("0.01"))
    else:
        wick = (base * Decimal("0.0022")).quantize(Decimal("0.01"))
    h = max(o, c) + wick
    low_p = max(Decimal("0.01"), min(o, c) - wick)
    return o, h, low_p, c


class _E2EBinanceVenue:
    """Offline Binance USD-M mock transport serving consistent 5m/1h/premium/exchangeInfo."""

    def __init__(self, clock: _FakeClock) -> None:
        self.clock = clock
        self.info = build_offline_exchange_info_fixtures()["standard_core3_proxy"]
        # Enforce realistic live Binance BTCUSDT minNotional=$100, ETH=$20, SOL=$5.
        min_notional_map = {"BTCUSDT": "100", "ETHUSDT": "20", "SOLUSDT": "5"}
        for row in self.info["symbols"]:
            row["status"] = "TRADING"
            sym = row["symbol"]
            if sym in min_notional_map:
                for flt in row["filters"]:
                    if flt.get("filterType") == "MIN_NOTIONAL":
                        flt["notional"] = min_notional_map[sym]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.scheme == "https" and request.url.host == HOST
        route = request.url.path
        params = dict(request.url.params)
        if route == TIME:
            return httpx.Response(200, json={"serverTime": self.clock.wall_ms})
        if route == INSTRUMENTS:
            return httpx.Response(200, json=self.info)
        if route == FUNDING:
            return httpx.Response(200, json=[])
        if route == MARK:
            sym = params["symbol"]
            bar_open = (self.clock.wall_ms // FIVE_MIN_MS) * FIVE_MIN_MS - FIVE_MIN_MS
            _, _, _, c = _regime_5m_ohlc(sym, bar_open)
            return httpx.Response(
                200, json={"symbol": sym, "markPrice": str(c), "time": self.clock.wall_ms}
            )
        if route == KLINES:
            sym = params["symbol"]
            interval = params["interval"]
            width = INTERVALS[interval]
            start = int(params["startTime"])
            end = int(params["endTime"])
            rows: list[list[Any]] = []
            for opened in range(start, end + width, width):
                if interval == "5m":
                    o, h, low_p, c = _regime_5m_ohlc(sym, opened)
                    vol = Decimal("120")
                    tbv = Decimal("78")
                else:
                    sub_bars = [_regime_5m_ohlc(sym, opened + k * FIVE_MIN_MS) for k in range(12)]
                    o = sub_bars[0][0]
                    h = max(b[1] for b in sub_bars)
                    low_p = min(b[2] for b in sub_bars)
                    c = sub_bars[-1][3]
                    vol = Decimal("1440")
                    tbv = Decimal("936")
                qvol = (vol * c).quantize(Decimal("0.01"))
                rows.append(
                    [
                        opened,
                        str(o),
                        str(h),
                        str(low_p),
                        str(c),
                        str(vol),
                        opened + width - 1,
                        str(qvol),
                        500,
                        str(tbv),
                        str((tbv * c).quantize(Decimal("0.01"))),
                        "0",
                    ]
                )
            return httpx.Response(200, json=rows)
        if route == PREMIUM_KLINES:
            sym = params["symbol"]
            interval = params["interval"]
            width = INTERVALS[interval]
            start = int(params["startTime"])
            end = int(params["endTime"])
            rows = []
            for opened in range(start, end + width, width):
                p_close = Decimal("0.0001")  # Healthy positive premium (> -5 bps veto)
                rows.append(
                    [
                        opened,
                        str(p_close),
                        "0.00012",
                        "0.00008",
                        str(p_close),
                        "0",
                        opened + width - 1,
                        "0",
                        0,
                        "0",
                        "0",
                        "0",
                    ]
                )
            return httpx.Response(200, json=rows)
        raise AssertionError(f"Unexpected Binance route {route}")


def _make_e2e_s2_transport(as_of_ms: int) -> httpx.MockTransport:
    """Offline mock transport for Yahoo QQQ, DefiLlama stablecoin, Farside BTC ETF (risk-on)."""
    # 30 daily observations ending just before as_of_ms with rising QQQ, stablecoin, positive ETF flow.
    base_dt = datetime.fromtimestamp(as_of_ms / 1000, tz=UTC).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    qqq_ts = [int((base_dt.timestamp()) - (30 - i) * 86400 + 21 * 3600) for i in range(30)]
    qqq_px = [500.0 + i * 1.25 for i in range(30)]
    llama_rows = [
        {
            "date": str(int(base_dt.timestamp()) - (30 - i) * 86400),
            "totalCirculatingUSD": {"peggedUSD": 210_000_000_000.0 + i * 250_000_000.0},
        }
        for i in range(30)
    ]
    farside_rows = []
    for i in range(2, 31):
        d_str = datetime.fromtimestamp(
            int(base_dt.timestamp()) - (31 - i) * 86400, tz=UTC
        ).strftime("%d %b %Y")
        farside_rows.append(f"<tr><td>{d_str}</td><td>140.0</td><td>185.5</td></tr>")
    farside_html = (
        "<html><body><table><thead><tr><th>Date</th><th>IBIT</th><th>Total</th></tr></thead>"
        f"<tbody>{''.join(farside_rows)}</tbody></table></body></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(YAHOO_CHART_BASE_URL):
            return httpx.Response(
                200,
                text=json.dumps(
                    {
                        "chart": {
                            "result": [
                                {"timestamp": qqq_ts, "indicators": {"quote": [{"close": qqq_px}]}}
                            ],
                            "error": None,
                        }
                    }
                ),
            )
        if url == DEFILLAMA_STABLECOIN_URL:
            return httpx.Response(200, text=json.dumps(llama_rows))
        if url == FARSIDE_BTC_ETF_URL:
            return httpx.Response(200, text=farside_html)
        return httpx.Response(404, request=request)

    return httpx.MockTransport(handler)


def _write_real_sp2_manifest(
    directory: Path,
    *,
    strategy_id: str,
    min_notional_buffer: Decimal = Decimal("1.02"),
) -> tuple[Path, CandidateManifestV2]:
    directory.mkdir(parents=True, exist_ok=True)
    plugin_path = directory / "sp2_candidate.py"
    plugin_path.write_text(_REAL_SP2_PLUGIN_WRAPPER, encoding="utf-8")
    art_sha = compute_file_sha256(plugin_path)
    params = build_preset_parameters(strategy_id)
    exec_profile = ExecutionProfileSpecV2(
        profile_id=f"{strategy_id.lower()}_e2e",
        netting_mode="unified_net",
        rounding_mode="ROUND_FLOOR",
        deadband_abs=Decimal("0.01"),
        deadband_rel=Decimal("0.12"),
        max_gross_leverage=Decimal("1.85"),
        max_leg_leverage=Decimal("0.95"),
        min_notional_aware=True,
        step_round_aware=True,
        min_notional_buffer=min_notional_buffer,
        btc_policy="allow",
    )
    manifest = CandidateManifestV2.build(
        strategy_id=strategy_id,
        strategy_version="1.0.0",
        plugin_module="sp2_candidate.py",
        plugin_class="PortfolioPlugin",
        symbols=MAJORS_3,
        primary_cadence="1h",
        active_cadence="5m",
        warmup_bars={"1h": WARMUP_HOURS, "5m": 12},
        required_s2_series=REQUIRED_S2_SERIES_WAVE0,
        s2_max_staleness_ms=DEFAULT_S2_MAX_STALENESS_MS,
        parameters=params,
        execution_profile=exec_profile,
        catastrophe_stop=DEFAULT_CATASTROPHE_STOP_V4,
        governance_ceiling="ELIGIBLE_ALLOWED",
        artifact_sha256=art_sha,
    )
    manifest_path = directory / "candidate_manifest.json"
    manifest_path.write_text(manifest.to_json() + "\n", encoding="utf-8")
    return manifest_path, manifest


def _leverage_brackets_fixture() -> list[dict[str, Any]]:
    return [
        {
            "symbol": sym,
            "brackets": [
                {
                    "bracket": 1,
                    "initialLeverage": 50,
                    "notionalCap": "50000",
                    "notionalFloor": "0",
                    "maintMarginRatio": "0.01",
                    "cum": "0",
                }
            ],
        }
        for sym in MAJORS_3
    ]


def test_v4_full_e2e_pipeline_real_sp2_hotswap_suppression_recovery_and_api_contract(
    tmp_path: Path,
) -> None:
    # ------------------------------------------------------------------
    # 1. Build REAL SHA-256 verified manifests for DEF-3M and BAL-3M
    # ------------------------------------------------------------------
    def_manifest_path, def_manifest = _write_real_sp2_manifest(
        tmp_path / "artifacts/def_3m",
        strategy_id="SP2_DEFENSIVE_RB5_R1B_3M",
        min_notional_buffer=Decimal("1.02"),
    )
    bal_manifest_path, bal_manifest = _write_real_sp2_manifest(
        tmp_path / "artifacts/bal_3m",
        strategy_id="SP2_BALANCED_RB5_R1B_3M",
        min_notional_buffer=Decimal("1.02"),
    )

    # ------------------------------------------------------------------
    # 2. Run REAL MarketFeedV2 -> CrossAssetFrameV2 (gk_5m, rv_5m, prem_mean, S2, venue_rules)
    # ------------------------------------------------------------------
    clock = _FakeClock(wall_ms=SLOT_0_MS + 5_000)
    binance_venue = _E2EBinanceVenue(clock)
    feed_state_root = tmp_path / "feed_state"

    def _new_feed(*, with_exog_transport: bool = False) -> MarketFeedV2:
        return MarketFeedV2(
            state_root=feed_state_root,
            symbols=MAJORS_3,
            warmup_hours=WARMUP_HOURS,
            warmup_5m=12,
            premium_interval="5m",
            replay_dev_mode=True,
            transport=httpx.MockTransport(binance_venue),
            exogenous_transport=_make_e2e_s2_transport(SLOT_0_MS) if with_exog_transport else None,
            exogenous_cache_path=feed_state_root / "exogenous" / "s2_cache.json",
            leverage_brackets_payload=_leverage_brackets_fixture(),
            clock=clock.now,
            sampler=clock.sample,
            sleep=lambda _: None,
        )

    feed = _new_feed(with_exog_transport=True)
    with feed.client:
        feed.ensure_filters()
        frame_0, marks_0, _ = feed.build_slot(
            SLOT_0_MS, latest=False, include_5m=False, fetch_funding=False
        )

    _assert_no_floats(frame_0)
    # Verify S2 snapshot wired cleanly and fresh for all Wave-0 required series.
    s2_snap = S2SnapshotV2.from_context_payload(frame_0.context)
    assert s2_snap is not None
    assert frame_0.context["exogenous_s2_status"]["all_required_fresh"] is True
    for s2_key in REQUIRED_S2_SERIES_WAVE0:
        assert s2_snap.latest_fresh(s2_key, SLOT_0_MS) is not None
    assert EXOGENOUS_S2_CONTEXT_KEY in frame_0.context

    # Verify HourlyFeatureBarV2.source["gk_5m"] exact parity & Priority 1 usage in SP2PortfolioPlugin!
    btc_bars = frame_0.bars["BTCUSDT"]["1h"]
    assert len(btc_bars) == WARMUP_HOURS
    last_btc_bar = btc_bars[-1]
    assert isinstance(last_btc_bar, HourlyFeatureBarV2)
    assert type(last_btc_bar.source["gk_5m"]) is str
    assert DECIMAL_STR_RE.fullmatch(last_btc_bar.source["gk_5m"]) is not None
    assert "e" not in last_btc_bar.source["gk_5m"].lower()

    # Exact parity against 12 constituent 5m bars using studio's compute_gk_from_ohlc formula:
    ref_gk_last = sum(
        compute_gk_from_ohlc(
            *(float(x) for x in _regime_5m_ohlc("BTCUSDT", last_btc_bar.open_ms + k * FIVE_MIN_MS))
        )
        for k in range(12)
    )
    assert abs(float(Decimal(last_btc_bar.source["gk_5m"])) - ref_gk_last) < 1e-12
    # Confirm 5m sum differs from 1h OHLC Priority-3 fallback so we prove Priority 1 was actually used!
    fallback_1h_gk = compute_gk_from_ohlc(
        float(last_btc_bar.open),
        float(last_btc_bar.high),
        float(last_btc_bar.low),
        float(last_btc_bar.close),
    )
    assert abs(ref_gk_last - fallback_1h_gk) > 1e-7

    # Direct plugin check confirming Priority 1 bar.source["gk_5m"] enters SP2PortfolioEngine state!
    loaded_def = ManifestLoader().load(def_manifest_path)
    direct_dec = loaded_def.plugin.evaluate_portfolio_v2(frame_0)
    assert direct_dec.next_state is not None
    stored_gk_last = float(direct_dec.next_state.payload["sym"]["BTCUSDT"]["gk_5m"][-1])
    assert abs(stored_gk_last - float(Decimal(last_btc_bar.source["gk_5m"]))) < 1e-15
    assert abs(stored_gk_last - fallback_1h_gk) > 1e-7
    # Real SP2PortfolioPlugin emitted genuine non-zero weights on BTC, ETH, SOL!
    assert direct_dec.target_weights["BTCUSDT"] > ZERO
    assert direct_dec.target_weights["ETHUSDT"] > ZERO
    assert direct_dec.target_weights["SOLUSDT"] > ZERO
    assert direct_dec.gross_leverage <= Decimal("1.85")
    assert set(direct_dec.catastrophe_stops.keys()) == set(MAJORS_3)

    # ------------------------------------------------------------------
    # 3. Full Pipeline Execution: DEF-3M Live ($500) + Multi-Tier Shadow ($500/$1k/$2k/$5k)
    # ------------------------------------------------------------------
    state_root = tmp_path / "e2e_runtime_state"
    manifests_file = state_root / ACTIVE_MANIFESTS_RELPATH
    manifests_file.parent.mkdir(parents=True, exist_ok=True)
    manifests_file.write_text(
        json.dumps(
            {
                "schema_version": ACTIVE_MANIFESTS_SCHEMA,
                "primary_manifest": str(def_manifest_path),
                "shadow_manifests": [str(def_manifest_path)],
                "shadow_tiers_usdt": ["500", "1000", "2000", "5000"],
            }
        ),
        encoding="utf-8",
    )

    sim_clock = [SLOT_0_MS]
    cfg = Config(state_root, trade_mode="SIMULATION", build_pin="v4-e2e-def3m")

    def _live_filter_resolver(sym: str, ts_ms: int):
        return feed.resolve_filter(sym, ts_ms)

    worker_def = ExecutionWorker(
        cfg,
        now=lambda: sim_clock[0],
        initial_cash=Decimal("500"),
        filter_resolver=_live_filter_resolver,
        rebalance_impact_bps=Decimal("5.0"),
    )
    assert worker_def.portfolio_enabled and worker_def.loaded_primary is not None
    assert worker_def.loaded_primary.strategy_id == "SP2_DEFENSIVE_RB5_R1B_3M"
    assert worker_def.loaded_primary.spec_sha256 == def_manifest.spec_sha256

    runtime_def = PilotRuntime(cfg, worker_def, filter_resolver=_live_filter_resolver)

    # Cycle 1 (SLOT_0_MS): Real SP2PortfolioPlugin -> $500 Live-Sim + $500/$1k/$2k/$5k Shadow!
    obs_0 = runtime_def.run_cycle(frame_0, marks=marks_0)
    shadow_rec_0 = obs_0["SP2_DEFENSIVE_RB5_R1B_3M"]
    assert set(shadow_rec_0.tier_snapshots.keys()) == {"500", "1000", "2000", "5000"}

    # Honest $500 BTC UNFILLABLE_SUPPRESSED: 0 upward rounding, 0 cross-bar residual!
    btc_target_w_def = Decimal(worker_def.rebalancer.latest_decision["target_weights"]["BTCUSDT"])
    assert btc_target_w_def > ZERO
    assert btc_target_w_def * Decimal("500") < Decimal("102")  # Below BTC minNotional $100 * 1.02
    assert worker_def.engine.positions.get("BTCUSDT", ZERO) == ZERO  # NEVER rounded up!
    assert worker_def.rebalancer.suppressed_counts.get("BTCUSDT", 0) >= 1
    assert all(
        ev["residual_carried"] is False
        for ev in worker_def.rebalancer.recent_suppressed
        if ev["symbol"] == "BTCUSDT"
    )
    # Shadow $500 suppresses BTC identically; Shadow $5,000 fills BTC!
    assert shadow_rec_0.tier_snapshots["500"].suppressed_by_symbol.get("BTCUSDT", 0) >= 1
    assert "BTCUSDT" not in shadow_rec_0.tier_snapshots["500"].positions
    assert Decimal(shadow_rec_0.tier_snapshots["5000"].positions["BTCUSDT"]) > ZERO

    # ETH & SOL filled on $500 Live with full Catastrophe Algo-SL protection (uncovered == 0)!
    assert worker_def.engine.positions.get("ETHUSDT", ZERO) > ZERO
    assert worker_def.engine.positions.get("SOLUSDT", ZERO) > ZERO
    assert worker_def.engine.total_uncovered_protection_qty() == ZERO

    def_weights_cycle_0 = dict(worker_def.rebalancer.latest_decision["target_weights"])
    pre_crash_cash = worker_def.engine.cash
    pre_crash_positions = dict(worker_def.engine.positions)
    pre_crash_state_sha = worker_def.rebalancer.state.state_sha256
    assert worker_def.rebalancer.state.symbol == PORTFOLIO_STATE_SYMBOL

    # ------------------------------------------------------------------
    # 4. Forced Crash / Restart EXEC-08 0-Diff Recovery + Cycle 2 (+1h)
    # ------------------------------------------------------------------
    slot_1_ms = SLOT_0_MS + ONE_HOUR_MS
    clock.advance_to(slot_1_ms + 5_000)
    sim_clock[0] = slot_1_ms
    # Fresh MarketFeedV2 instance after restart reloads SQLite rolling cache + backfills +1h only!
    feed_1 = _new_feed(with_exog_transport=False)
    with feed_1.client:
        feed_1.ensure_filters()
        frame_1, marks_1, _ = feed_1.build_slot(
            slot_1_ms, latest=False, include_5m=False, fetch_funding=False, refresh_exogenous=False
        )
    assert feed_1.last_sync_stats is not None
    assert feed_1.last_sync_stats.backfilled_hours == 3

    def _live_filter_resolver_1(sym: str, ts_ms: int):
        return feed_1.resolve_filter(sym, ts_ms)

    # Cold process restart into a brand-new ExecutionWorker (EXEC-08 recovery from SQLite)!
    worker_restarted = ExecutionWorker(
        cfg,
        now=lambda: sim_clock[0],
        initial_cash=Decimal("500"),
        filter_resolver=_live_filter_resolver_1,
        rebalance_impact_bps=Decimal("5.0"),
    )
    assert worker_restarted.engine.account_state == AccountState.READY
    assert worker_restarted.engine.cash == pre_crash_cash
    assert worker_restarted.engine.positions == pre_crash_positions
    assert worker_restarted.engine.total_uncovered_protection_qty() == ZERO
    assert worker_restarted.rebalancer is not None
    assert worker_restarted.rebalancer.state is not None
    assert worker_restarted.rebalancer.state.state_sha256 == pre_crash_state_sha

    runtime_restarted = PilotRuntime(cfg, worker_restarted, filter_resolver=_live_filter_resolver_1)
    funding_1 = (
        (slot_1_ms, "BTCUSDT", Decimal("0.0004"), marks_1["BTCUSDT"]),
        (slot_1_ms, "ETHUSDT", Decimal("0.0002"), marks_1["ETHUSDT"]),
    )
    runtime_restarted.run_cycle(frame_1, marks=marks_1, funding=funding_1)
    assert worker_restarted.engine.total_uncovered_protection_qty() == ZERO
    # BTC still honestly suppressed at $500 across consecutive bars (0 cross-bar residual accumulation!).
    assert worker_restarted.engine.positions.get("BTCUSDT", ZERO) == ZERO
    assert worker_restarted.rebalancer.suppressed_counts["BTCUSDT"] >= 2

    # ------------------------------------------------------------------
    # 5. FastAPI GET /v1/attribution, GET /v1/ops, GET /v1/execution -> apiAdapter.ts Contract
    # ------------------------------------------------------------------
    app = create_app(cfg, now=lambda: sim_clock[0], execution_worker=worker_restarted)
    client = TestClient(app)

    attr_resp = client.get("/v1/attribution")
    ops_resp = client.get("/v1/ops")
    exec_resp = client.get("/v1/execution")
    assert attr_resp.status_code == 200
    assert ops_resp.status_code == 200
    assert exec_resp.status_code == 200

    attr_body = attr_resp.json()
    ops_body = ops_resp.json()
    exec_body = exec_resp.json()
    for body in (attr_body, ops_body, exec_body):
        _assert_no_floats(body)
        assert str(state_root) not in json.dumps(body)
        assert body["schema_version"] == "INFRA20_V1"
        assert body["freshness_status"] == "AVAILABLE"

    # Verify /v1/attribution canonical 4-way + live_vs_shadow exact conservation & 100% signal parity!
    four_way = attr_body["daily_portfolio_attribution"]
    assert four_way == attr_body["components"]["portfolio_four_way_attribution"]
    assert four_way["status"] == "AVAILABLE"
    assert four_way["live_source"] == "EXECUTION_WORKER"
    assert four_way["live_tier_usdt"] == "500"
    assert four_way["primary_reference_tier_usdt"] == "5000"
    assert set(four_way["shadow_tiers_summary"].keys()) == {"500", "1000", "2000", "5000"}
    latest_day = four_way["days"][0]
    assert latest_day["conservation_passed"] is True
    assert latest_day["conservation_residual_bps"] == "0"
    assert latest_day["signal_parity"]["matched_cycles"] == 2
    assert latest_day["signal_parity"]["mismatched_cycles"] == 0
    assert latest_day["signal_parity"]["parity_ratio"] == "1"
    assert latest_day["signal_parity"]["parity_pct"] == "100"
    assert latest_day["min_notional_lot_gap"]["unfillable_suppressed_by_symbol"]["BTCUSDT"] >= 2
    assert latest_day["funding_and_restart_diff"]["live_restart_count"] == 1

    # Verify /v1/attribution live_vs_shadow matches apps/terminal/src/adapters/apiAdapter.ts contract!
    lvs = attr_body["live_vs_shadow"]
    assert lvs is not None and lvs == attr_body["components"]["live_vs_shadow"]
    assert lvs["status"] == "AVAILABLE"
    assert isinstance(lvs["as_of_date"], str) and len(lvs["as_of_date"]) == 10
    for dec_key in (
        "live_equity_usdt",
        "shadow_equity_usdt",
        "signal_parity",
        "min_notional_lot_gap",
        "slippage_and_fee_diff",
        "funding_and_restart_diff",
    ):
        assert isinstance(lvs[dec_key], str)
        assert TERMINAL_DECIMAL_RE.fullmatch(lvs[dec_key]) is not None, (
            f"apiAdapter decimal() mismatch on {dec_key}={lvs[dec_key]!r}"
        )
    assert lvs["signal_parity"] == "100"

    # Verify /v1/ops & /v1/execution portfolio_manifest + registered_manifests match apiAdapter.ts!
    for endpoint_name, payload in (("ops", ops_body), ("execution", exec_body)):
        pm = payload["portfolio_manifest"]
        assert pm is not None, f"Missing portfolio_manifest on /v1/{endpoint_name}"
        assert pm["strategy_id"] == "SP2_DEFENSIVE_RB5_R1B_3M"
        assert pm["strategy_version"] == "1.0.0"
        assert pm["catastrophe_stop_status"] == "SIMULATED_PROTECTED"
        assert pm["algo_sl_status"] == "SIMULATED_PROTECTED"
        assert TERMINAL_DECIMAL_RE.fullmatch(pm["gross_leverage"]) is not None
        assert Decimal(pm["gross_leverage"]) <= Decimal("1.85")
        assert pm["max_gross_leverage"] == "1.85"
        assert pm["sleeve_weights"] is None
        for sym in MAJORS_3:
            assert TERMINAL_DECIMAL_RE.fullmatch(pm["target_weights"][sym]) is not None
            assert pm["symbol_weights"][sym] == pm["target_weights"][sym]

    assert any(
        m["strategy_id"] == "SP2_DEFENSIVE_RB5_R1B_3M" and m["observation_mode"] == "SIMULATION"
        for m in ops_body["registered_manifests"]
    )

    # ------------------------------------------------------------------
    # 6. Zero-Code Hot-Swap: DEF-3M <-> BAL-3M via active_manifests.json ONLY!
    # ------------------------------------------------------------------
    flat_res = worker_restarted.execute_command(
        command_id="e2e-flatten-before-swap",
        idempotency_key="e2e-flatten-before-swap-1",
        command_type="FLATTEN_REDUCE_ONLY",
        payload={"confirm": True},
    )
    assert flat_res["accepted"] is True
    assert all(q == ZERO for q in worker_restarted.engine.positions.values())

    # Swap ONLY active_manifests.json from DEF-3M to BAL-3M (zero infra edits!).
    manifests_file.write_text(
        json.dumps(
            {
                "schema_version": ACTIVE_MANIFESTS_SCHEMA,
                "primary_manifest": str(bal_manifest_path),
                "shadow_manifests": [str(bal_manifest_path)],
                "shadow_tiers_usdt": ["500", "1000", "2000", "5000"],
            }
        ),
        encoding="utf-8",
    )

    slot_2_ms = slot_1_ms + ONE_HOUR_MS
    clock.advance_to(slot_2_ms + 5_000)
    sim_clock[0] = slot_2_ms
    feed_2 = _new_feed(with_exog_transport=False)
    with feed_2.client:
        feed_2.ensure_filters()
        frame_2, marks_2, _ = feed_2.build_slot(
            slot_2_ms, latest=False, include_5m=False, fetch_funding=False, refresh_exogenous=False
        )

    def _live_filter_resolver_2(sym: str, ts_ms: int):
        return feed_2.resolve_filter(sym, ts_ms)

    worker_bal = ExecutionWorker(
        cfg,
        now=lambda: sim_clock[0],
        initial_cash=Decimal("500"),
        filter_resolver=_live_filter_resolver_2,
    )
    assert worker_bal.loaded_primary is not None
    assert worker_bal.loaded_primary.strategy_id == "SP2_BALANCED_RB5_R1B_3M"
    assert worker_bal.loaded_primary.spec_sha256 == bal_manifest.spec_sha256
    assert bal_manifest.spec_sha256 != def_manifest.spec_sha256

    runtime_bal = PilotRuntime(cfg, worker_bal, filter_resolver=_live_filter_resolver_2)
    runtime_bal.run_cycle(frame_2, marks=marks_2)
    assert worker_bal.engine.total_uncovered_protection_qty() == ZERO

    bal_weights_cycle_2 = dict(worker_bal.rebalancer.latest_decision["target_weights"])
    # Assert distinct portfolio weights/outputs between DEF-3M (gross_scale=1.05, 0.20/0.20 B1)
    # and BAL-3M (gross_scale=1.35, 0.32/0.23 B1) on the EXACT SAME infra pipeline!
    def_gross = sum((abs(Decimal(v)) for v in def_weights_cycle_0.values()), ZERO)
    bal_gross = sum((abs(Decimal(v)) for v in bal_weights_cycle_2.values()), ZERO)
    assert bal_weights_cycle_2 != def_weights_cycle_0
    assert bal_gross > def_gross
    assert bal_gross <= Decimal("1.85")

    # Verify /v1/ops reflects hot-swapped BAL-3M manifest immediately!
    app_bal = create_app(cfg, now=lambda: sim_clock[0], execution_worker=worker_bal)
    ops_bal = TestClient(app_bal).get("/v1/ops").json()
    _assert_no_floats(ops_bal)
    assert ops_bal["portfolio_manifest"]["strategy_id"] == "SP2_BALANCED_RB5_R1B_3M"
    assert ops_bal["portfolio_manifest"]["target_weights"] == bal_weights_cycle_2
    assert ops_bal["portfolio_manifest"]["symbol_weights"] == bal_weights_cycle_2
    assert ops_bal["portfolio_manifest"]["sleeve_weights"] is None
    assert ops_bal["portfolio_manifest"]["catastrophe_stop_status"] == "SIMULATED_PROTECTED"
    assert math.isfinite(float(ops_bal["portfolio_manifest"]["gross_leverage"]))
