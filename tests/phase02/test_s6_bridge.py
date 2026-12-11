import ast
import json
import os
import sqlite3
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from quant_agent_bridge import cli as bridge_cli
from quant_agent_bridge._primitives import BridgeError
from quant_agent_bridge.context_reader import (
    MAX_CONTEXT_BYTES,
    canonical_json_bytes,
    canonical_sha256,
    read_card_context,
)
from quant_agent_bridge.facade import AgentFacade
from quant_core.model import DecisionError
from quant_core.radar_runtime import radar_state_path

CONTEXT_READER_PATH = (
    Path(__file__).resolve().parents[2]
    / "packages/quant_agent_bridge/src/quant_agent_bridge/context_reader.py"
)


def call_bridge(*args, ok=True):
    executable = Path(sys.executable).with_name("quant-bridge")
    result = subprocess.run([str(executable), *map(str, args)], capture_output=True, text=True, timeout=15, check=False)
    assert (result.returncode == 0) == ok, (result.stdout, result.stderr)
    return json.loads(result.stdout if ok else result.stderr)


def make_market_context(
    card,
    *,
    namespace="RESEARCH_OFFLINE",
    basis="SYNTHETIC",
    as_of_ms=None,
    end_ms=None,
    available_at_ms=None,
    oi_status="OK",
):
    stamp = card["evaluation_receipt"]["source_published_venue_ms"] if as_of_ms is None else as_of_ms
    end = stamp - 60_000 if end_ms is None else end_ms
    avail = stamp if available_at_ms is None else available_at_ms
    symbol = card["symbol"]
    base_asset = symbol.removesuffix("USDT")
    hour_end = (end // 3_600_000) * 3_600_000
    return {
        "schema_version": "QUANT_MARKET_CONTEXT_V1",
        "algorithm_version": "S6.1",
        "symbol": symbol,
        "namespace": namespace,
        "basis": basis,
        "as_of_ms": stamp,
        "end_ms": end,
        "available_at_ms": avail,
        "source_sha": "c" * 64,
        "generation": 1,
        "context_status": "OK" if oi_status == "OK" else "PARTIAL",
        "context_reason": "" if oi_status == "OK" else "oi",
        "descriptive_only": True,
        "candle_completeness": {
            "5m": {"expected": 4032, "observed": 4032, "watermark_ms": end, "reason": ""},
            "15m": {"expected": 96, "observed": 96, "watermark_ms": end, "reason": ""},
            "1h": {"expected": 168, "observed": 168, "watermark_ms": hour_end, "reason": ""},
            "4h": {"expected": 90, "observed": 90, "watermark_ms": hour_end, "reason": ""},
            "1d": {"expected": 45, "observed": 45, "watermark_ms": hour_end, "reason": ""},
        },
        "features": {
            "regime": {
                "status": "OK",
                "reason": "",
                "event_ms": end,
                "available_ms": avail,
                "basis": "ESTIMATED_OHLCV_PROXY",
                "values": {"regime_1d_4h": "1D_UP|4H_RANGE"},
            },
            "vp7": {
                "status": "OK",
                "reason": "",
                "event_ms": end,
                "available_ms": avail,
                "basis": "ESTIMATED_OHLCV_PROXY",
                "values": {
                    "window_bars_5m": 2016,
                    "bin_width": "0.50",
                    "poc": "100.123456700",
                    "val": "98.00",
                    "vah": "102.00",
                    "vwap": "100.10",
                    "total_volume": "12345.6789000",
                    "bin_count": 20,
                    "vp_position": "AT_POC",
                },
            },
            "vp14": {
                "status": "OK",
                "reason": "",
                "event_ms": end,
                "available_ms": avail,
                "basis": "ESTIMATED_OHLCV_PROXY",
                "values": {
                    "window_bars_5m": 4032,
                    "bin_width": "0.50",
                    "poc": "99.50",
                    "val": "97.00",
                    "vah": "103.50",
                    "vwap": "99.80",
                    "total_volume": "25000.00",
                    "bin_count": 30,
                    "vp_position": "UPPER_VA",
                },
            },
            "pools": {
                "status": "OK",
                "reason": "",
                "event_ms": hour_end,
                "available_ms": avail,
                "basis": "ESTIMATED_OHLCV_PROXY",
                "values": {
                    "nearest_buy_side": [
                        {
                            "frame": "4h",
                            "pool_kind": "EQH",
                            "level_price": "103.00",
                            "touch_count": 2,
                            "distance_bps": "200.00",
                            "distance_atr": "1.25",
                        }
                    ],
                    "nearest_sell_side": [
                        {
                            "frame": "1h",
                            "pool_kind": "SWING_PIVOT",
                            "level_price": "98.00",
                            "touch_count": 1,
                            "distance_bps": "150.00",
                            "distance_atr": "0.95",
                        }
                    ],
                },
            },
            "flow": {
                "status": "OK",
                "reason": "",
                "event_ms": hour_end,
                "available_ms": avail,
                "basis": "ESTIMATED_OHLCV_TAKER_PROXY",
                "values": {
                    "cvd_24h_ratio": "0.1234567",
                    "latest_1h_delta_ratio": "-0.0500",
                    "latest_1h_sfp_side": None,
                    "latest_1h_sfp_status": "NO_RAW_SFP",
                    "latest_1h_absorption_ratio": None,
                    "latest_1h_cvd_divergence_D": None,
                },
            },
            "activity": {
                "status": "OK",
                "reason": "",
                "event_ms": hour_end,
                "available_ms": avail,
                "basis": "ESTIMATED_OHLCV_TAKER_PROXY",
                "values": {"signed": "-0.2400", "absolute": "0.2400"},
            },
            "compression": {
                "status": "OK",
                "reason": "",
                "event_ms": end,
                "available_ms": avail,
                "basis": "ESTIMATED_OHLCV_TAKER_PROXY",
                "values": {"variance": "0.0123", "z": "1.45"},
            },
            "oi": {
                "status": oi_status,
                "reason": "" if oi_status == "OK" else "UNIT_UNKNOWN",
                "event_ms": hour_end,
                "available_ms": avail if oi_status == "OK" else None,
                "basis": "EXCHANGE_REPORTED_AGGREGATE",
                "values": {
                    "lag5": {
                        "lag_ms": 300_000,
                        "status": "OK" if oi_status == "OK" else "UNIT_UNKNOWN",
                        "start_ms": hour_end - 3_900_000,
                        "end_ms": hour_end - 300_000,
                        "receipt_ms": None,
                        "available_ms": avail if oi_status == "OK" else None,
                        "age_ms": 360_000 if oi_status == "OK" else None,
                        "base_asset": base_asset if oi_status == "OK" else None,
                        "delta_base": "12.50" if oi_status == "OK" else None,
                    },
                    "lag15": {
                        "lag_ms": 900_000,
                        "status": "OK" if oi_status == "OK" else "UNIT_UNKNOWN",
                        "start_ms": hour_end - 4_500_000,
                        "end_ms": hour_end - 900_000,
                        "receipt_ms": None,
                        "available_ms": avail if oi_status == "OK" else None,
                        "age_ms": 960_000 if oi_status == "OK" else None,
                        "base_asset": base_asset if oi_status == "OK" else None,
                        "delta_base": "15.75" if oi_status == "OK" else None,
                    },
                },
            },
            "funding": {
                "status": "OK",
                "reason": "",
                "event_ms": hour_end,
                "available_ms": avail,
                "basis": "EXCHANGE_REPORTED_AGGREGATE",
                "values": {"rate": "0.00010000", "age_ms": 300_000},
            },
        },
    }


def make_envelope(card, ctx, *, card_id=None, card_sha=None, context_sha=None):
    return {
        "schema": "S6_CARD_CONTEXT_V1",
        "card_id": card["card_id"] if card_id is None else card_id,
        "card_sha": canonical_sha256(card) if card_sha is None else card_sha,
        "context_sha": canonical_sha256(ctx) if context_sha is None else context_sha,
        "context": ctx,
    }


def write_sidecar(state: Path, card_id: str, raw: bytes, *, dir_mode=0o700, file_mode=0o600) -> Path:
    state.mkdir(mode=dir_mode, parents=True, exist_ok=True)
    state.chmod(dir_mode)
    radar = state / "radar-v2"
    radar.mkdir(mode=dir_mode, exist_ok=True)
    radar.chmod(dir_mode)
    ctx_dir = radar / "card-context"
    ctx_dir.mkdir(mode=dir_mode, exist_ok=True)
    ctx_dir.chmod(dir_mode)
    path = ctx_dir / f"{card_id}.json"
    path.write_bytes(raw)
    path.chmod(file_mode)
    return path


def test_context_reader_uses_stdlib_only():
    tree = ast.parse(CONTEXT_READER_PATH.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"relative import forbidden in context_reader.py: {node.module}"
            if node.module:
                imported.add(node.module.split(".")[0])
    assert imported <= sys.stdlib_module_names


def test_rc2_six_queries_render_feedback_send_and_cli_regression(core_state, private_state, write_card):
    state, scan, _cards = core_state
    db_bytes = (state / "decision.sqlite").read_bytes()
    ev_bytes = (state / "market_evidence.sqlite").read_bytes()
    before_files = sorted(os.listdir(state))

    facade = AgentFacade(state)
    latest = facade.query("latest")
    assert sorted(c["symbol"] for c in latest) == ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    target = latest[0]
    assert facade.query("card", card_id=target["card_id"]) == target
    assert facade.query("events", limit=2) == facade.reader.events()[-2:]
    assert facade.query("health")["journal_integrity"] == "OK"
    assert facade.query("replay", symbol="BTCUSDT")["status"] == "REPLAY_MATCH"
    assert call_bridge("query", "--kind", "latest", "--state", state) == latest
    assert call_bridge("query", "--kind", "health", "--state", state)["latest_scan_ms"] == scan["as_of_ms"]
    assert len(call_bridge("render", "--state", state)) == 3
    assert all(row["status"] == "DRY_RUN" for row in call_bridge("send", "--state", state))
    assert before_files == sorted(os.listdir(state))
    assert db_bytes == (state / "decision.sqlite").read_bytes()
    assert ev_bytes == (state / "market_evidence.sqlite").read_bytes()

    episode = {"episode_id": "ep-rc2", "group_id": "grp-rc2", "symbol": "BTCUSDT"}
    first = write_card(episode=episode)
    second = write_card(episode=episode, stamp=first["evaluated_ms"] + 1)
    ep_facade = AgentFacade(private_state)
    assert ep_facade.query("episode", episode_id="ep-rc2") == [first, second]
    assert ep_facade.query("episode", episode_id="ep-rc2", limit=1, before_ms=second["evaluated_ms"]) == [first]
    fb = call_bridge(
        "feedback",
        "--state",
        private_state,
        "--card-id",
        second["card_id"],
        "--operator-id",
        "op-rc2",
        "--action",
        "NOTE",
        "--time-ms",
        second["evaluated_ms"] + 1,
        "--note",
        "保持回归",
    )
    assert fb["action"] == "NOTE" and fb["exchange_fill_status"] == "UNKNOWN"
    assert call_bridge("send", "--radar-v2", "--state", state, ok=False) == {"error": "INVALID_ARGUMENT"}
    assert call_bridge("journal-add", "--state", state, ok=False) == {"error": "INVALID_ARGUMENT"}


@pytest.mark.parametrize("symbol", ["BTCUSDT", "ETHUSDT", "SOLUSDT"])
@pytest.mark.parametrize("lane", ["SYNTHETIC_QA_ONLY", "PERSONAL_PUBLIC_MARKET_GENUINE"])
def test_market_context_query_by_symbol_and_card_id_both_lanes(private_state, write_card, symbol, lane):
    card = write_card(symbol=symbol, lane=lane, status="WATCH")
    namespace = "LIVE_PUBLIC" if lane == "PERSONAL_PUBLIC_MARKET_GENUINE" else "RESEARCH_OFFLINE"
    basis = "DURABLE_PUBLICATION" if lane == "PERSONAL_PUBLIC_MARKET_GENUINE" else "SYNTHETIC"
    ctx = make_market_context(card, namespace=namespace, basis=basis)
    write_sidecar(radar_state_path(private_state), card["card_id"], canonical_json_bytes(make_envelope(card, ctx)))

    facade = AgentFacade(private_state)
    by_sym = facade.query("market_context", symbol=symbol)
    by_id = facade.query("market_context", card_id=card["card_id"])
    cli_sym = call_bridge("query", "--kind", "market_context", "--symbol", symbol, "--state", private_state)
    cli_id = call_bridge("query", "--kind", "market_context", "--card-id", card["card_id"], "--state", private_state)

    assert by_sym == by_id == cli_sym == cli_id
    assert by_sym["schema"] == "S6_CONTEXT_QUERY_V1"
    assert by_sym["card_id"] == card["card_id"]
    assert by_sym["symbol"] == symbol
    assert by_sym["as_of_ms"] == card["evaluation_receipt"]["source_published_venue_ms"]
    assert by_sym["account"] == "UNAVAILABLE"
    assert by_sym["market_status"] == "WATCH"
    assert by_sym["reason"] == ""
    assert by_sym["context"]["features"]["vp7"]["values"]["poc"] == "100.123456700"
    assert by_sym["context"]["features"]["vp7"]["values"]["total_volume"] == "12345.6789000"


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"symbol": "ETHUSDT", "card_id": "a" * 64},
        {"symbol": "DOGEUSDT"},
        {"symbol": "/etc/passwd"},
        {"symbol": "../ETHUSDT"},
        {"symbol": "https://example.com"},
        {"symbol": ""},
        {"symbol": 123},
        {"card_id": ""},
        {"card_id": "a" * 63},
        {"card_id": "A" * 64},
        {"card_id": "z" * 64},
        {"card_id": "/tmp/a.json"},
        {"symbol": "ETHUSDT", "episode_id": "ep-1"},
        {"symbol": "ETHUSDT", "before_ms": 1_735_689_720_000},
        {"symbol": "ETHUSDT", "limit": 10},
        {"symbol": "ETHUSDT", "limit": True},
        {"card_id": "a" * 64, "limit": 49},
    ],
)
def test_market_context_rejects_invalid_selectors_and_extra_args(private_state, write_card, kwargs):
    write_card(symbol="ETHUSDT")
    facade = AgentFacade(private_state)
    with pytest.raises(BridgeError, match="^INVALID_ARGUMENT$"):
        facade.query("market_context", **kwargs)


def test_market_context_cli_rejects_invalid_selectors_and_extra_args(private_state, write_card):
    card = write_card(symbol="ETHUSDT")
    assert call_bridge("query", "--kind", "market_context", "--state", private_state, ok=False) == {
        "error": "INVALID_ARGUMENT"
    }
    assert call_bridge(
        "query",
        "--kind",
        "market_context",
        "--symbol",
        "ETHUSDT",
        "--card-id",
        card["card_id"],
        "--state",
        private_state,
        ok=False,
    ) == {"error": "INVALID_ARGUMENT"}
    assert call_bridge(
        "query",
        "--kind",
        "market_context",
        "--symbol",
        "ETHUSDT",
        "--limit",
        "10",
        "--state",
        private_state,
        ok=False,
    ) == {"error": "INVALID_ARGUMENT"}
    assert call_bridge(
        "query",
        "--kind",
        "market_context",
        "--symbol",
        "ETHUSDT",
        "--episode-id",
        "ep-1",
        "--state",
        private_state,
        ok=False,
    ) == {"error": "INVALID_ARGUMENT"}
    assert call_bridge(
        "query",
        "--kind",
        "market_context",
        "--symbol",
        "ETHUSDT",
        "--before-ms",
        "1735689720000",
        "--state",
        private_state,
        ok=False,
    ) == {"error": "INVALID_ARGUMENT"}


def test_missing_card_and_no_fallback_to_older_card(private_state, write_card):
    older = write_card(symbol="ETHUSDT", stamp=1_735_689_720_000)
    write_sidecar(radar_state_path(private_state), older["card_id"], canonical_json_bytes(make_envelope(older, make_market_context(older))))
    newer = write_card(symbol="ETHUSDT", stamp=1_735_690_020_000)

    facade = AgentFacade(private_state)
    with pytest.raises(BridgeError, match="^NOT_FOUND$"):
        facade.query("market_context", symbol="SOLUSDT")
    with pytest.raises(BridgeError, match="^NOT_FOUND$"):
        facade.query("market_context", card_id="f" * 64)

    res = facade.query("market_context", symbol="ETHUSDT")
    assert res == {
        "schema": "S6_CONTEXT_QUERY_V1",
        "card_id": newer["card_id"],
        "symbol": "ETHUSDT",
        "as_of_ms": newer["evaluation_receipt"]["source_published_venue_ms"],
        "account": "UNAVAILABLE",
        "market_status": newer["market_status"],
        "context": None,
        "reason": "CONTEXT_ABSENT",
    }
    assert facade.query("market_context", card_id=older["card_id"])["reason"] == ""


def test_market_context_without_radar_root_returns_absent(private_state, write_card):
    card = write_card()
    radar = radar_state_path(private_state)
    assert not radar.exists()
    result = AgentFacade(private_state).market_context(card_id=card["card_id"])
    assert result["reason"] == "CONTEXT_ABSENT"
    assert result["context"] is None
    assert not radar.exists()


def test_absent_sidecar_does_not_create_dirs_and_missing_stamp_is_unverified(private_state, write_card):
    card = write_card(symbol="BTCUSDT")
    facade = AgentFacade(private_state)
    radar_root = radar_state_path(private_state)
    radar_root.mkdir(mode=0o700)
    before = sorted(os.listdir(private_state))

    res = facade.query("market_context", symbol="BTCUSDT")
    assert res["reason"] == "CONTEXT_ABSENT"
    assert res["context"] is None
    assert not (radar_root / "radar-v2").exists()
    assert sorted(os.listdir(private_state)) == before

    # Create the nested Radar V2 root only (without card-context) -> still CONTEXT_ABSENT.
    (radar_root / "radar-v2").mkdir(mode=0o700)
    assert facade.query("market_context", symbol="BTCUSDT")["reason"] == "CONTEXT_ABSENT"
    assert not (radar_root / "radar-v2" / "card-context").exists()

    # Card without source_published_venue_ms -> UNVERIFIED_BINDING even if sidecar exists.
    unverified_card = deepcopy(card)
    unverified_card["evaluation_receipt"] = {"source_lane": "SYNTHETIC_QA_ONLY"}
    ctx = make_market_context(card)
    write_sidecar(radar_state_path(private_state), card["card_id"], canonical_json_bytes(make_envelope(unverified_card, ctx)))
    unverified_res = read_card_context(radar_state_path(private_state), unverified_card, card_lane="SYNTHETIC")
    assert unverified_res == {
        "schema": "S6_CONTEXT_QUERY_V1",
        "card_id": card["card_id"],
        "symbol": "BTCUSDT",
        "as_of_ms": None,
        "account": "UNAVAILABLE",
        "market_status": card["market_status"],
        "context": None,
        "reason": "UNVERIFIED_BINDING",
    }


def _mutate_invalid_variants(card):
    base_ctx = make_market_context(card)

    def packed(ctx, **env_overrides):
        env = make_envelope(card, ctx)
        env.update(env_overrides)
        return canonical_json_bytes(env)

    wrong_card_id = packed(base_ctx, card_id="0" * 64)
    wrong_card_sha = packed(base_ctx, card_sha="0" * 64)
    wrong_ctx_sha = packed(base_ctx, context_sha="0" * 64)
    wrong_env_schema = packed(base_ctx, schema="WRONG_SCHEMA")
    extra_env_key = canonical_json_bytes({**make_envelope(card, base_ctx), "extra": 1})

    wrong_sym = deepcopy(base_ctx)
    wrong_sym["symbol"] = "ETHUSDT"
    wrong_asof = deepcopy(base_ctx)
    wrong_asof["as_of_ms"] += 1
    future_end = deepcopy(base_ctx)
    future_end["end_ms"] = future_end["as_of_ms"] + 1
    future_avail = deepcopy(base_ctx)
    future_avail["available_at_ms"] = future_avail["as_of_ms"] + 1
    future_wm = deepcopy(base_ctx)
    future_wm["candle_completeness"]["5m"]["watermark_ms"] = future_wm["as_of_ms"] + 1
    future_blk_avail = deepcopy(base_ctx)
    future_blk_avail["features"]["vp7"]["available_ms"] = future_blk_avail["as_of_ms"] + 1
    future_oi = deepcopy(base_ctx)
    future_oi["features"]["oi"]["values"]["lag5"]["available_ms"] = future_oi["as_of_ms"] + 1

    archive_ctx = make_market_context(card, namespace="RESEARCH_OFFLINE", basis="ARCHIVE_FINAL_BAR")
    live_ctx = make_market_context(card, namespace="LIVE_PUBLIC", basis="DURABLE_PUBLICATION")
    bad_live_basis = make_market_context(card, namespace="LIVE_PUBLIC", basis="SYNTHETIC")

    non_desc = deepcopy(base_ctx)
    non_desc["descriptive_only"] = False
    bool_gen = deepcopy(base_ctx)
    bool_gen["generation"] = True
    extra_ctx_key = deepcopy(base_ctx)
    extra_ctx_key["extra"] = "x"
    bad_dec = deepcopy(base_ctx)
    bad_dec["features"]["vp7"]["values"]["poc"] = "1e2"
    bad_oi_ok = deepcopy(base_ctx)
    bad_oi_ok["features"]["oi"]["values"]["lag5"]["delta_base"] = None
    bad_oi_err = deepcopy(base_ctx)
    bad_oi_err["features"]["oi"]["values"]["lag5"]["status"] = "STALE"
    bad_oi_err["features"]["oi"]["values"]["lag5"]["delta_base"] = "1.0"
    bad_blk_err = deepcopy(base_ctx)
    bad_blk_err["features"]["vp7"]["status"] = "DATA_GAP"
    bad_blk_err["features"]["vp7"]["reason"] = "DATA_GAP:5m"
    # values left non-null -> violates allOf else branch
    bad_blk_ok = deepcopy(base_ctx)
    bad_blk_ok["features"]["regime"]["reason"] = "unexpected"

    dup_json = b'{"schema":"S6_CARD_CONTEXT_V1","schema":"S6_CARD_CONTEXT_V1","secret":"LEAK_SENTINEL"}'
    nan_json = b'{"schema":"S6_CARD_CONTEXT_V1","x":NaN,"secret":"LEAK_SENTINEL"}'
    float_json = b'{"schema":"S6_CARD_CONTEXT_V1","x":1.5,"secret":"LEAK_SENTINEL"}'
    oversize_json = canonical_json_bytes(
        {
            **make_envelope(card, base_ctx),
            "padding": "A" * (MAX_CONTEXT_BYTES + 100),
        }
    )

    return {
        "wrong_card_id": wrong_card_id,
        "wrong_card_sha": wrong_card_sha,
        "wrong_ctx_sha": wrong_ctx_sha,
        "wrong_env_schema": wrong_env_schema,
        "extra_env_key": extra_env_key,
        "wrong_sym": packed(wrong_sym),
        "wrong_asof": packed(wrong_asof),
        "future_end": packed(future_end),
        "future_avail": packed(future_avail),
        "future_wm": packed(future_wm),
        "future_blk_avail": packed(future_blk_avail),
        "future_oi": packed(future_oi),
        "archive_basis": packed(archive_ctx),
        "wrong_lane_live": packed(live_ctx),
        "bad_live_basis": packed(bad_live_basis),
        "non_desc": packed(non_desc),
        "bool_gen": packed(bool_gen),
        "extra_ctx_key": packed(extra_ctx_key),
        "bad_dec": packed(bad_dec),
        "bad_oi_ok": packed(bad_oi_ok),
        "bad_oi_err": packed(bad_oi_err),
        "bad_blk_err": packed(bad_blk_err),
        "bad_blk_ok": packed(bad_blk_ok),
        "dup_json": dup_json,
        "nan_json": nan_json,
        "float_json": float_json,
        "oversize_json": oversize_json,
        "non_utf8": b"\xff\xfe\xfdLEAK_SENTINEL",
    }


def test_context_invalid_variants_and_no_leaked_content(private_state, write_card):
    card = write_card(symbol="BTCUSDT", lane="SYNTHETIC_QA_ONLY")
    facade = AgentFacade(private_state)
    variants = _mutate_invalid_variants(card)

    for name, raw in variants.items():
        write_sidecar(radar_state_path(private_state), card["card_id"], raw)
        res = facade.query("market_context", card_id=card["card_id"])
        assert res["reason"] == "CONTEXT_INVALID", name
        assert res["context"] is None, name
        assert res["account"] == "UNAVAILABLE", name
        assert "LEAK_SENTINEL" not in json.dumps(res, ensure_ascii=False)

    # Also verify GENUINE rejects SYNTHETIC and ARCHIVE_FINAL_BAR contexts.
    genuine_card = write_card(symbol="ETHUSDT", lane="PERSONAL_PUBLIC_MARKET_GENUINE")
    for bad_ns, bad_basis in [
        ("RESEARCH_OFFLINE", "SYNTHETIC"),
        ("RESEARCH_OFFLINE", "ARCHIVE_FINAL_BAR"),
    ]:
        bad_ctx = make_market_context(genuine_card, namespace=bad_ns, basis=bad_basis)
        write_sidecar(
            radar_state_path(private_state),
            genuine_card["card_id"],
            canonical_json_bytes(make_envelope(genuine_card, bad_ctx)),
        )
        res = facade.query("market_context", card_id=genuine_card["card_id"])
        assert res["reason"] == "CONTEXT_INVALID"
        assert res["context"] is None


def test_filesystem_security_failures_return_source_unavailable(private_state, write_card, tmp_path):
    card = write_card(symbol="BTCUSDT")
    raw = canonical_json_bytes(make_envelope(card, make_market_context(card)))
    facade = AgentFacade(private_state)

    # 1. File permission too permissive (0644, 0640, 0700)
    path = write_sidecar(radar_state_path(private_state), card["card_id"], raw)
    for bad_mode in (0o644, 0o640, 0o700):
        path.chmod(bad_mode)
        assert facade.query("market_context", card_id=card["card_id"])["reason"] == "SOURCE_UNAVAILABLE"
    path.chmod(0o600)

    # 2. Hardlink (st_nlink == 2)
    hardlink = tmp_path / "hardlink.json"
    os.link(path, hardlink)
    try:
        assert facade.query("market_context", card_id=card["card_id"])["reason"] == "SOURCE_UNAVAILABLE"
    finally:
        hardlink.unlink()

    # 3. Symlinked JSON file (and dangling symlink)
    target = tmp_path / "target.json"
    target.write_bytes(raw)
    target.chmod(0o600)
    path.unlink()
    path.symlink_to(target)
    assert facade.query("market_context", card_id=card["card_id"])["reason"] == "SOURCE_UNAVAILABLE"
    target.unlink()
    assert facade.query("market_context", card_id=card["card_id"])["reason"] == "SOURCE_UNAVAILABLE"
    path.unlink()

    # 4. Directory in place of <card_id>.json
    path.mkdir(mode=0o700)
    assert facade.query("market_context", card_id=card["card_id"])["reason"] == "SOURCE_UNAVAILABLE"
    path.rmdir()

    # 5. Bad dir permissions on card-context, Radar's nested root, and Radar state root.
    path = write_sidecar(radar_state_path(private_state), card["card_id"], raw)
    radar_root = radar_state_path(private_state)
    ctx_dir = radar_root / "radar-v2" / "card-context"
    radar_dir = radar_root / "radar-v2"
    ctx_dir.chmod(0o755)
    assert facade.query("market_context", card_id=card["card_id"])["reason"] == "SOURCE_UNAVAILABLE"
    ctx_dir.chmod(0o700)
    radar_dir.chmod(0o755)
    assert facade.query("market_context", card_id=card["card_id"])["reason"] == "SOURCE_UNAVAILABLE"
    radar_dir.chmod(0o700)
    radar_root.chmod(0o755)
    assert facade.query("market_context", card_id=card["card_id"])["reason"] == "SOURCE_UNAVAILABLE"
    radar_root.chmod(0o700)

    # 6. Symlinked card-context directory
    real_ctx_dir = tmp_path / "real-card-context"
    real_ctx_dir.mkdir(mode=0o700)
    (real_ctx_dir / f"{card['card_id']}.json").write_bytes(raw)
    (real_ctx_dir / f"{card['card_id']}.json").chmod(0o600)
    path.unlink()
    ctx_dir.rmdir()
    ctx_dir.symlink_to(real_ctx_dir)
    assert facade.query("market_context", card_id=card["card_id"])["reason"] == "SOURCE_UNAVAILABLE"


def test_corrupt_journal_fails_closed_even_with_valid_sidecar(private_state, write_card):
    card = write_card(symbol="BTCUSDT")
    write_sidecar(radar_state_path(private_state), card["card_id"], canonical_json_bytes(make_envelope(card, make_market_context(card))))
    (private_state / "decision.sqlite").write_bytes(b"corrupted journal bytes")

    facade = AgentFacade(private_state)
    with pytest.raises(DecisionError, match="^JOURNAL_"):
        facade.query("market_context", symbol="BTCUSDT")
    with pytest.raises(DecisionError, match="^JOURNAL_"):
        facade.query("market_context", card_id=card["card_id"])
    assert call_bridge("query", "--kind", "market_context", "--symbol", "BTCUSDT", "--state", private_state, ok=False)[
        "error"
    ].startswith("JOURNAL_")


def test_cli_render_radar_v2_is_explicit_opt_in(private_state, write_card):
    btc = write_card(symbol="BTCUSDT", status="WATCH")
    eth = write_card(symbol="ETHUSDT", status="NO_SETUP")
    write_sidecar(radar_state_path(private_state), btc["card_id"], canonical_json_bytes(make_envelope(btc, make_market_context(btc))))

    v1_btc = call_bridge("render", "--state", private_state, "--card-id", btc["card_id"])
    from quant_agent_bridge.v6_cards import render_opportunity
    from quant_agent_bridge.v6_opportunity_view import build_unified_opportunity_view

    facade = AgentFacade(private_state)
    assert v1_btc == render_opportunity(build_unified_opportunity_view(btc), btc)
    for card in (btc, eth):
        context = facade.market_context(card_id=card["card_id"])
        assert context["reason"] == ("" if card is btc else "CONTEXT_ABSENT")
        expected = render_opportunity(build_unified_opportunity_view(card, market_context=context), card)
        assert call_bridge("render", "--radar-v2", "--state", private_state, "--card-id", card["card_id"]) == expected

    all_v2 = call_bridge("render", "--radar-v2", "--state", private_state)
    assert {item["header"]["title"]["content"] for item in all_v2} == {"BTCUSDT", "ETHUSDT"}
    assert isinstance(bridge_cli.parser(), bridge_cli.JSONParser)
    assert isinstance(sqlite3.sqlite_version, str)


def test_s9_default_off_fail_closed(private_state, monkeypatch):
    from quant_agent_bridge.feishu_sender import FeishuSender

    with pytest.raises(BridgeError, match="^S9_DEFAULT_OFF_DISABLED$"):
        AgentFacade(private_state, s9_cycle_id="a" * 64)

    facade = AgentFacade(private_state)
    with pytest.raises(BridgeError, match="^S9_DEFAULT_OFF_DISABLED$"):
        FeishuSender(facade).send("a" * 64, s9_cycle_id="a" * 64)

    monkeypatch.setattr(bridge_cli, "s9_activation_present", lambda _: True)
    with pytest.raises(BridgeError, match="^S9_DEFAULT_OFF_DISABLED$"):
        bridge_cli.product_facade(private_state)


@pytest.mark.parametrize("marker", ("activation", "leftover_shadow", "dangling_activation"))
def test_core_b2_writer_blocks_any_s9_activation_marker(private_state, marker):
    from quant_core.cli import require_b2_writer
    from quant_core.runtime_state import radar_state_path
    from quant_transport.routes import SourceBlocked

    require_b2_writer(private_state)
    if marker == "leftover_shadow":
        (radar_state_path(private_state) / "s9").mkdir(parents=True)
    else:
        record = private_state / "s9-product.json"
        if marker == "activation":
            record.write_text("{}")
        else:
            record.symlink_to(private_state / "missing.json")
    with pytest.raises(SourceBlocked, match="S9_B2_WRITER_DISABLED"):
        require_b2_writer(private_state)
