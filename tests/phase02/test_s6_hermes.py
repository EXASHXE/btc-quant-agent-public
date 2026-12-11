import hashlib
import importlib.util
import json
import sys
from contextvars import ContextVar
from pathlib import Path
from types import ModuleType
from types import SimpleNamespace as Data

import pytest

from quant_agent_bridge.hermes_adapter import HOME_CHAT
from quant_core.radar_runtime import radar_state_path

ASSETS = Path(__file__).resolve().parents[2] / "packages/quant_agent_bridge/hermes_assets"
SENDER = "ou_s6_paired_sender"
ACTOR = "tenant-s6-user"


def canonical_bytes(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def canonical_sha(obj):
    return hashlib.sha256(canonical_bytes(obj)).hexdigest()


def make_s6_context(card):
    stamp = card["evaluation_receipt"]["source_published_venue_ms"]
    end = stamp - 60_000
    hour_end = (end // 3_600_000) * 3_600_000
    symbol = card["symbol"]
    base_asset = symbol.removesuffix("USDT")
    return {
        "schema_version": "QUANT_MARKET_CONTEXT_V1",
        "algorithm_version": "S6.1",
        "symbol": symbol,
        "namespace": "RESEARCH_OFFLINE",
        "basis": "SYNTHETIC",
        "as_of_ms": stamp,
        "end_ms": end,
        "available_at_ms": stamp,
        "source_sha": "c" * 64,
        "generation": 1,
        "context_status": "OK",
        "context_reason": "",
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
                "available_ms": stamp,
                "basis": "ESTIMATED_OHLCV_PROXY",
                "values": {"regime_1d_4h": "1D_UP|4H_RANGE"},
            },
            "vp7": {
                "status": "OK",
                "reason": "",
                "event_ms": end,
                "available_ms": stamp,
                "basis": "ESTIMATED_OHLCV_PROXY",
                "values": {
                    "window_bars_5m": 2016,
                    "bin_width": "0.50",
                    "poc": "100.00",
                    "val": "98.00",
                    "vah": "102.00",
                    "vwap": "100.05",
                    "total_volume": "9999.00",
                    "bin_count": 12,
                    "vp_position": "AT_POC",
                },
            },
            "vp14": {
                "status": "OK",
                "reason": "",
                "event_ms": end,
                "available_ms": stamp,
                "basis": "ESTIMATED_OHLCV_PROXY",
                "values": {
                    "window_bars_5m": 4032,
                    "bin_width": "0.50",
                    "poc": "99.00",
                    "val": "97.00",
                    "vah": "103.00",
                    "vwap": "99.50",
                    "total_volume": "19999.00",
                    "bin_count": 18,
                    "vp_position": "UPPER_VA",
                },
            },
            "pools": {
                "status": "OK",
                "reason": "",
                "event_ms": hour_end,
                "available_ms": stamp,
                "basis": "ESTIMATED_OHLCV_PROXY",
                "values": {"nearest_buy_side": [], "nearest_sell_side": []},
            },
            "flow": {
                "status": "OK",
                "reason": "",
                "event_ms": hour_end,
                "available_ms": stamp,
                "basis": "ESTIMATED_OHLCV_TAKER_PROXY",
                "values": {
                    "cvd_24h_ratio": "0.11",
                    "latest_1h_delta_ratio": "0.02",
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
                "available_ms": stamp,
                "basis": "ESTIMATED_OHLCV_TAKER_PROXY",
                "values": {"signed": "0.24", "absolute": "0.24"},
            },
            "compression": {
                "status": "OK",
                "reason": "",
                "event_ms": end,
                "available_ms": stamp,
                "basis": "ESTIMATED_OHLCV_TAKER_PROXY",
                "values": {"variance": "0.01", "z": "1.20"},
            },
            "oi": {
                "status": "OK",
                "reason": "",
                "event_ms": hour_end,
                "available_ms": stamp,
                "basis": "EXCHANGE_REPORTED_AGGREGATE",
                "values": {
                    "lag5": {
                        "lag_ms": 300_000,
                        "status": "OK",
                        "start_ms": hour_end - 3_900_000,
                        "end_ms": hour_end - 300_000,
                        "receipt_ms": None,
                        "available_ms": stamp,
                        "age_ms": 360_000,
                        "base_asset": base_asset,
                        "delta_base": "5.5",
                    },
                    "lag15": {
                        "lag_ms": 900_000,
                        "status": "OK",
                        "start_ms": hour_end - 4_500_000,
                        "end_ms": hour_end - 900_000,
                        "receipt_ms": None,
                        "available_ms": stamp,
                        "age_ms": 960_000,
                        "base_asset": base_asset,
                        "delta_base": "8.0",
                    },
                },
            },
            "funding": {
                "status": "OK",
                "reason": "",
                "event_ms": hour_end,
                "available_ms": stamp,
                "basis": "EXCHANGE_REPORTED_AGGREGATE",
                "values": {"rate": "0.0001", "age_ms": 300_000},
            },
        },
    }


def write_sidecar(state: Path, card):
    ctx = make_s6_context(card)
    env = {
        "schema": "S6_CARD_CONTEXT_V1",
        "card_id": card["card_id"],
        "card_sha": canonical_sha(card),
        "context_sha": canonical_sha(ctx),
        "context": ctx,
    }
    radar_root = radar_state_path(state)
    radar_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    radar_root.chmod(0o700)
    radar = radar_root / "radar-v2"
    radar.mkdir(mode=0o700, exist_ok=True)
    ctx_dir = radar / "card-context"
    ctx_dir.mkdir(mode=0o700, exist_ok=True)
    path = ctx_dir / f"{card['card_id']}.json"
    path.write_bytes(canonical_bytes(env))
    path.chmod(0o600)


@pytest.fixture
def s5_plugin(monkeypatch):
    session = ModuleType("gateway.session_context")
    session._SESSION_TURN_EVENT = ContextVar("turn", default=None)
    bound = {}
    session.bound_session_env = lambda key: bound.get(key, "")
    monkeypatch.setitem(sys.modules, session.__name__, session)
    spec = importlib.util.spec_from_file_location("test_s6_quant_s5", ASSETS / "plugins/quant-s5/__init__.py")
    plugin = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, plugin)
    monkeypatch.setattr(sys, "path", list(sys.path))
    spec.loader.exec_module(plugin)
    return plugin, session._SESSION_TURN_EVENT, bound


def admit_home_turn(plugin, turn, bound, *, text="查看 ETH 市场结构", msg_id="om_s6_1", stamp=1_735_689_720_000):
    source = Data(platform=Data(value="feishu"), chat_id=HOME_CHAT, is_bot=False)
    event = Data(source=source, text=text, internal=False, message_id=msg_id, sender_id=lambda: ACTOR)
    event.raw_message = Data(
        event=Data(
            sender=Data(sender_id=Data(open_id=SENDER, user_id=ACTOR), sender_type="user"),
            message=Data(create_time=str(stamp), message_id=msg_id, chat_id=HOME_CHAT),
        )
    )
    bound.clear()
    bound.update(
        {
            "HERMES_SESSION_PLATFORM": "feishu",
            "HERMES_SESSION_CHAT_ID": HOME_CHAT,
            "HERMES_SESSION_ACTOR_ID": ACTOR,
        }
    )
    assert plugin.capture_ingress(event) is None
    event.raw_message = None
    turn.set(event)
    return event


@pytest.fixture
def authorized_s5_plugin(s5_plugin, tmp_path, monkeypatch):
    plugin, turn, bound = s5_plugin
    policy = tmp_path / "synthetic-approved.json"
    policy.write_text(json.dumps({SENDER: {}}))
    policy.chmod(0o600)
    monkeypatch.setattr(plugin, "POLICY", policy)
    admit_home_turn(plugin, turn, bound)
    return plugin


def test_hermes_runtime_paths_use_explicit_bindings(s5_plugin, monkeypatch, tmp_path):
    plugin, _, _ = s5_plugin
    operator, radar = tmp_path / "operator", tmp_path / "radar"
    monkeypatch.setenv("QUANT_HERMES_OPERATOR", str(operator))
    monkeypatch.setenv("QUANT_HERMES_RADAR", str(radar))
    assert plugin._operator_path() == operator
    assert plugin.radar_state_path(operator) == radar
    assert plugin.radar_state_path(tmp_path / "other") == tmp_path / "other-radar-v2"

    monkeypatch.delenv("QUANT_HERMES_OPERATOR")
    monkeypatch.delenv("QUANT_HERMES_RADAR")
    runtime_config = tmp_path / "runtime.json"
    runtime_config.write_text(json.dumps({
        "schema": "QUANT_RUNTIME_CONFIG_V1",
        "profile": "linux_standard",
        "environment": "production",
        "credentials_mode": "systemd_load_credential",
        "paths": {"root": str(tmp_path)},
    }))
    monkeypatch.setenv("QUANT_RUNTIME_CONFIG", str(runtime_config))
    assert plugin._operator_path() == tmp_path / "var/lib/quant/operator"
    assert plugin.radar_state_path(plugin._operator_path()) == tmp_path / "var/lib/quant/radar"


def test_hermes_register_exposes_market_context_enum_and_only_s5_tools(s5_plugin):
    plugin, _, _ = s5_plugin
    hooks = {}
    tools = {}

    class RegistryCtx:
        def register_hook(self, name, fn):
            hooks[name] = fn

        def register_tool(self, *, name, toolset, schema, handler):
            tools[name] = {"toolset": toolset, "schema": schema, "handler": handler}

    plugin.register(RegistryCtx())
    assert set(hooks) == {"pre_gateway_dispatch", "pre_tool_call"}
    assert set(tools) == {
        "quant_query",
        "quant_feedback",
        "quant_market_context",
        "quant_account_overlay",
        "quant_manual_journal",
    }
    assert plugin.TOOLS == {
        "quant_query",
        "quant_feedback",
        "quant_market_context",
        "quant_account_overlay",
        "quant_manual_journal",
        "skill_view",
        "skills_list",
    }
    assert "market_context" in tools["quant_query"]["schema"]["parameters"]["properties"]["kind"]["enum"]
    assert list(plugin.KINDS) == ["latest", "card", "episode", "events", "health", "replay", "market_context"]


def test_hermes_quant_query_market_context_roundtrip_and_absent(
    s5_plugin, tmp_path, private_state, write_card, monkeypatch
):
    plugin, turn, bound = s5_plugin
    eth = write_card(symbol="ETHUSDT", status="WATCH")
    btc = write_card(symbol="BTCUSDT", status="NO_SETUP")
    write_sidecar(private_state, eth)
    policy = tmp_path / "approved.json"
    policy.write_text(json.dumps({SENDER: {}}))
    policy.chmod(0o600)
    monkeypatch.setattr(plugin, "STATE", private_state)
    monkeypatch.setattr(plugin, "POLICY", policy)

    tools = {}

    class RegistryCtx:
        def register_hook(self, _name, _fn):
            pass

        def register_tool(self, *, name, toolset, schema, handler):
            tools[name] = handler

    plugin.register(RegistryCtx())
    admit_home_turn(plugin, turn, bound)

    eth_res = json.loads(tools["quant_query"]({"kind": "market_context", "symbol": "ETHUSDT"}))
    assert eth_res["schema"] == "S6_CONTEXT_QUERY_V1"
    assert eth_res["card_id"] == eth["card_id"]
    assert eth_res["account"] == "UNAVAILABLE"
    assert eth_res["market_status"] == "WATCH"
    assert eth_res["reason"] == ""
    assert eth_res["context"]["symbol"] == "ETHUSDT"

    by_id = json.loads(tools["quant_query"]({"kind": "market_context", "card_id": eth["card_id"]}))
    assert by_id == eth_res

    btc_res = json.loads(tools["quant_query"]({"kind": "market_context", "symbol": "BTCUSDT"}))
    assert btc_res["card_id"] == btc["card_id"]
    assert btc_res["reason"] == "CONTEXT_ABSENT"
    assert btc_res["context"] is None

    # Regression: SOL missing snapshot -> NOT_FOUND, old kinds still work.
    assert json.loads(tools["quant_query"]({"kind": "market_context", "symbol": "SOLUSDT"})) == {"error": "NOT_FOUND"}
    assert len(json.loads(tools["quant_query"]({"kind": "latest"}))) == 2
    assert json.loads(tools["quant_query"]({"kind": "health"}))["journal_integrity"] == "OK"


def test_hermes_authorization_extra_args_guard_and_size_cap(
    s5_plugin, tmp_path, private_state, write_card, monkeypatch
):
    plugin, turn, bound = s5_plugin
    eth = write_card(symbol="ETHUSDT")
    write_sidecar(private_state, eth)
    policy = tmp_path / "approved.json"
    policy.write_text(json.dumps({SENDER: {}}))
    policy.chmod(0o600)
    monkeypatch.setattr(plugin, "STATE", private_state)
    monkeypatch.setattr(plugin, "POLICY", policy)

    # Extra/invalid arguments fail closed.
    admit_home_turn(plugin, turn, bound, msg_id="om_s6_2")
    for bad_args in (
        {},
        {"kind": "market_context"},
        {"kind": "market_context", "symbol": "ETHUSDT", "unexpected": True},
        {"kind": "market_context", "symbol": "DOGEUSDT"},
        {"kind": "market_context", "symbol": "ETHUSDT", "card_id": eth["card_id"]},
        {"kind": "market_context", "symbol": "ETHUSDT", "limit": 1},
        {"kind": "market_context", "symbol": "ETHUSDT", "episode_id": "ep-1"},
        {"kind": "market_context", "symbol": "ETHUSDT", "before_ms": 1_735_689_720_000},
    ):
        assert json.loads(plugin.response(plugin.query, bad_args)) == {"error": "INVALID_ARGUMENT"}

    # Toolset guard blocks non-allowlisted tools in home chat.
    assert plugin.guard_home_tools("terminal")["action"] == "block"
    assert plugin.guard_home_tools("quant_query") is None

    # Unauthorized origin / tampered turn text / wrong chat / unpaired sender / bad policy fail closed.
    event = admit_home_turn(plugin, turn, bound, msg_id="om_s6_3")
    event.text = "tampered message"
    assert json.loads(plugin.response(plugin.query, {"kind": "market_context", "symbol": "ETHUSDT"})) == {
        "error": "HERMES_ORIGIN_UNAUTHORIZED"
    }

    admit_home_turn(plugin, turn, bound, msg_id="om_s6_4")
    bound["HERMES_SESSION_CHAT_ID"] = "oc_unapproved"
    assert json.loads(plugin.response(plugin.query, {"kind": "market_context", "symbol": "ETHUSDT"})) == {
        "error": "HERMES_ORIGIN_UNAUTHORIZED"
    }

    admit_home_turn(plugin, turn, bound, msg_id="om_s6_5")
    policy.write_text(json.dumps({"ou_someone_else": {}}))
    assert json.loads(plugin.response(plugin.query, {"kind": "market_context", "symbol": "ETHUSDT"})) == {
        "error": "HERMES_SENDER_UNAUTHORIZED"
    }

    policy.chmod(0o644)
    assert json.loads(plugin.response(plugin.query, {"kind": "market_context", "symbol": "ETHUSDT"})) == {
        "error": "HERMES_POLICY_UNAVAILABLE"
    }

    # Size cap is enforced.
    policy.chmod(0o600)
    policy.write_text(json.dumps({SENDER: {}}))
    admit_home_turn(plugin, turn, bound, msg_id="om_s6_6")
    monkeypatch.setattr(plugin, "MAX_TOOL_BYTES", 128)
    assert json.loads(plugin.response(plugin.query, {"kind": "market_context", "symbol": "ETHUSDT"})) == {
        "error": "RESULT_TOO_LARGE"
    }


def test_analysis_followup_keeps_human_ingress_and_does_not_open_a_proactive_lease(
    s5_plugin, tmp_path, monkeypatch, private_state, write_card,
):
    from quant_core.radar_runtime import radar_state_path

    plugin, turn, bound = s5_plugin
    card = write_card(symbol="ETHUSDT")
    policy = tmp_path / "synthetic-approved.json"
    policy.write_text(json.dumps({SENDER: {}}))
    policy.chmod(0o600)
    monkeypatch.setattr(plugin, "STATE", private_state)
    monkeypatch.setattr(plugin, "POLICY", policy)
    selector = {"kind": "card", "card_id": card["card_id"]}
    bound.update({"HERMES_SESSION_PLATFORM": "api_server", "HERMES_SESSION_KEY": "run_" + "a"*32,
                  "HERMES_SESSION_CHAT_ID": HOME_CHAT, "HERMES_SESSION_ACTOR_ID": ACTOR})
    assert json.loads(plugin.response(plugin.query, selector)) == {"error": "HERMES_ORIGIN_UNAUTHORIZED"}
    # A native ID, declared key or matching Feishu field is no substitute for the captured human turn.
    bound["HERMES_SESSION_KEY"] = "quant:proactive:v1"
    assert json.loads(plugin.response(plugin.query, selector)) == {"error": "HERMES_ORIGIN_UNAUTHORIZED"}
    admit_home_turn(plugin, turn, bound, msg_id="om_d1_analysis")
    assert json.loads(plugin.response(plugin.query, selector))["card_id"] == card["card_id"]
    assert json.loads(plugin.response(plugin.query, {"kind": "analysis", "card_id": card["card_id"], "limit": 3})) == {
        "error": "INVALID_ARGUMENT"
    }
    assert not radar_state_path(private_state).exists()
    monkeypatch.setattr(plugin, "monotonic", lambda: 10**12)
    assert json.loads(plugin.response(plugin.query, selector)) == {"error": "HERMES_ORIGIN_UNAUTHORIZED"}
