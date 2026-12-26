"""Integration coverage of REST, scope isolation, causal data and immutable fixtures."""

import hashlib
import json
import shutil
import sqlite3
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from quant_api.app import create_app
from quant_api.config import DOMAINS, FRAMES, Config
from quant_api.terminal_store import APP_ID
from tests.infra20._legacy_store_ddl import INCIDENTS_SCHEMA_V1, WATCH_SCHEMA

from quant_core.account_context import RISK_SCHEMA, _snapshot_pin
from quant_core.cli import offline_scope
from quant_core.collector import ORIGIN_FIXTURE, collect
from quant_core.engine_v1 import base_card
from quant_core.event_bus import EVENT_BUS_ALL_DDL
from quant_core.fixtures import FixtureClock, FixtureTransport
from quant_core.journal import Journal
from quant_core.model import DEFAULT_POLICY, encode
from quant_core.monitoring_contracts import utc_timestamp
from quant_core.prospective_scorecard import _DDL as SCORE_SCHEMA
from quant_core.runtime_telemetry import _RUNTIME_CYCLES_DDL
from quant_core.trade_planner import SymbolTradingRulesV1, plan_trade
from quant_transport.budget import BudgetLedger
from quant_transport.layer2_store import CAPTURE_STATUS_DDL
from quant_transport.layer2_store import DDL as ACCOUNT_SCHEMA

APPROVAL = "a" * 64
EP = "b" * 64
CARD = "c" * 64
TICK_DDL = "CREATE TABLE ticks (tick INTEGER PRIMARY KEY, day TEXT NOT NULL, state TEXT NOT NULL, cycles INTEGER NOT NULL, requests INTEGER NOT NULL, weight INTEGER NOT NULL)"


def db_create(config, store, schema):
    path = config.domain(store)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _, app, ver = DOMAINS[store]
    db = sqlite3.connect(path)
    db.execute(f"PRAGMA application_id={app}")
    db.execute(f"PRAGMA user_version={max(ver) if isinstance(ver, tuple) else ver}")
    for statement in schema:
        db.execute(statement)
    db.commit()
    return db


@pytest.fixture(scope="module")
def market_fixture(tmp_path_factory):
    root = tmp_path_factory.mktemp("verified_market")
    root.chmod(0o700)
    clock = FixtureClock()
    ledger = BudgetLedger(root / "market_evidence.sqlite", clock=clock, boot="fixture")
    publication = collect(
        ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock), origin=ORIGIN_FIXTURE
    )
    return root / "market_evidence.sqlite", max(clock.venue_ms, publication["as_of_ms"]) + 1000


@pytest.fixture
def env(tmp_path, market_fixture):
    path, now = market_fixture
    clock = [now]
    config = Config(
        tmp_path,
        allow_fixture_market=True,
        private_approval_sha256=APPROVAL,
        private_approval_expires_ms=now + 120_000,
    )
    config.domain("market_evidence").parent.mkdir(mode=0o700)
    shutil.copyfile(path, config.domain("market_evidence"))
    journal = Journal(config.domain("decision"), create=True, policy=DEFAULT_POLICY)
    episode = {
        "episode_id": EP,
        "group_id": "g-fixture",
        "symbol": "BTCUSDT",
        "direction": "LONG",
        "family": "TREND_PULLBACK",
        "expires_at_ms": now + 90_000,
        "structural_invalidation": "90.000",
        "frozen_at_ms": now - 5000,
    }
    card = base_card(
        "BTCUSDT",
        now - 1000,
        None,
        card_id=CARD,
        episode_id=EP,
        episode=episode,
        market_status="WATCH",
        episode_state="CANDIDATE",
        plan={
            "entry_low": "100.00",
            "entry_high": "102.0",
            "hard_stop": "90.00",
            "targets": [{"label": "TP1", "status": "ESTABLISHED", "price": "120.00"}],
        },
    )
    with journal.connect(write=True) as db:
        journal.add_episode(db, episode)
        journal.publish(
            db, card, [("PUBLICATION", {"status": "WATCH", "evaluated_venue_ms": now - 1000})]
        )
    with db_create(config, "radar_ops", [TICK_DDL, *EVENT_BUS_ALL_DDL, *_RUNTIME_CYCLES_DDL]) as db:
        db.execute(
            "INSERT INTO ticks VALUES(?,?,?,?,?,?)", (now - 1000, "fixture", "DONE", 1, 20, 100)
        )
    db.close()
    with db_create(config, "guardian_ticks", [TICK_DDL]) as db:
        db.execute("INSERT INTO ticks VALUES(?,?,?,?,?,?)", (now - 500, "fixture", "DONE", 1, 0, 0))
    db.close()
    db_create(config, "prospective_scorecard", SCORE_SCHEMA).close()
    with db_create(config, "workspace_state", [*INCIDENTS_SCHEMA_V1, *WATCH_SCHEMA]) as db:
        db.execute(
            """INSERT INTO guardian_incidents(incident_id,fingerprint,episode_seq,account_scope_digest,symbol,
            position_side,direction,alert_type,source_position_key,is_off_universe,first_seen_ms,last_seen_ms,
            occurrence_count,current_severity,max_severity,state,evidence_freshness,last_protection_status,last_alert_id)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "incident1",
                "fp",
                1,
                "private-digest",
                "XRPUSDT",
                "BOTH",
                "LONG",
                "MISSING_STOP",
                "private-key",
                1,
                now - 2000,
                now - 1000,
                2,
                "CRITICAL",
                "CRITICAL",
                "ACTIVE",
                "FRESH",
                "UNPROTECTED",
                "alert",
            ),
        )
        db.execute(
            """INSERT INTO guardian_incident_notifications(notification_key,incident_id,trigger_reason,
            delivery_label,bypass_llm,state,time_ms,message_id) VALUES(?,?,?,?,?,?,?,?)""",
            (
                "notify",
                "incident1",
                "INITIAL_CRITICAL",
                "DETERMINISTIC_ALERT_NO_LLM",
                1,
                "PROVIDER_ACK",
                now - 500,
                "secret-provider-id",
            ),
        )
        db.execute(
            "INSERT INTO watchlist VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                EP,
                "BTCUSDT",
                CARD,
                None,
                "WATCH",
                "private-principal",
                "private-idempotency",
                "secret note",
                utc_timestamp(now - 2000),
                utc_timestamp(now - 1000),
            ),
        )
    db.close()
    captured = now - 1000
    stamp = utc_timestamp(captured)
    account = {
        "risk": {
            "schema": RISK_SCHEMA,
            "captured_utc": stamp,
            "freshness": "FRESH",
            "margin_mode": "SINGLE_ASSET",
            "total_equity_usdt": "1000.00",
            "available_margin_usdt": "900",
            "initial_margin_usdt": "100",
            "gross_exposure_usdt": "100",
            "net_exposure_usdt": "100",
            "effective_leverage": "0.1",
            "open_position_count": 1,
        },
        "position_snapshots": [
            {
                "symbol": "XRPUSDT",
                "side": "BOTH",
                "position_qty": "100.00",
                "entry_price": "1.00",
                "mark_price": "1.00",
                "notional_usdt": "100.00",
                "unrealized_pnl_usdt": "0.00",
                "margin_mode": "SINGLE_ASSET",
                "liquidation_price": "0.1",
            }
        ],
        "open_orders": {
            "captured_utc": stamp,
            "normal_orders_status": "OK",
            "algo_orders_status": "OK",
            "orders": [
                {
                    "order_id": "private-order-id",
                    "symbol": "XRPUSDT",
                    "side": "SELL",
                    "order_type": "STOP_MARKET",
                    "category": "ALGO",
                    "reduce_only": True,
                    "price": None,
                    "stop_price": "0.90",
                    "orig_qty": "100",
                    "status": "NEW",
                    "updated_utc": stamp,
                    "position_side": "BOTH",
                    "executed_qty": "0",
                    "remaining_qty": "100",
                    "close_position": False,
                }
            ],
        },
    }
    account["context"] = {
        "schema": "QUANT_ACCOUNT_CONTEXT_V1",
        "status": "FRESH",
        "as_of_utc": stamp,
        **{
            k: account["risk"][k]
            for k in (
                "gross_exposure_usdt",
                "net_exposure_usdt",
                "effective_leverage",
                "initial_margin_usdt",
                "available_margin_usdt",
            )
        },
    }
    account["positions"] = [
        {"symbol": s, "gross_exposure_usdt": "0", "net_exposure_usdt": "0"}
        for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT")
    ]
    payload = encode(account)
    with db_create(config, "account_context", [*ACCOUNT_SCHEMA, CAPTURE_STATUS_DDL]) as db:
        db.execute(
            "INSERT INTO account_snapshot VALUES(1,?,?,?,?,?,?)",
            (
                APPROVAL,
                captured,
                1000,
                "boot-fixture",
                payload,
                _snapshot_pin(APPROVAL, captured, 1000, "boot-fixture", payload),
            ),
        )
        db.execute("INSERT INTO capture_status VALUES(1,1,'AVAILABLE',NULL,NULL,NULL)")
    db.close()
    app = create_app(config, now=lambda: clock[0])
    pub = app.state.store.issue("public", ["public_read"], now + 2_000_000, now_ms=now)
    private = app.state.store.issue(
        "private", ["public_read", "private_read"], now + 2_000_000, now_ms=now
    )
    return (
        config,
        clock,
        app,
        TestClient(app),
        {"Authorization": f"Bearer {pub}"},
        {"Authorization": f"Bearer {private}"},
    )


def envelope(data, status="AVAILABLE"):
    assert data["schema_version"] == "INFRA20_V1"
    assert data["freshness_status"] == status
    assert "as_of_ms" in data and "provenance" in data


def assert_no_float(value):
    if isinstance(value, dict):
        for item in value.values():
            assert_no_float(item)
    elif isinstance(value, list):
        for item in value:
            assert_no_float(item)
    else:
        assert not isinstance(value, float)


def hashes(config):
    return {name: hashlib.sha256(config.domain(name).read_bytes()).hexdigest() for name in DOMAINS}


def test_rest_complete_and_core_immutable(env):
    config, _clock, app, client, pub, private = env
    before = hashes(config)
    health = client.get("/v1/health").json()
    envelope(health)
    assert health["trade_mode"] == "DISABLED"
    assert set(DOMAINS) <= set(health["databases"])
    assert all(
        health["databases"][name]["status"] == "AVAILABLE" and health["databases"][name]["read_only"]
        for name in DOMAINS
    )
    panorama = client.get("/v1/market", headers=pub).json()
    envelope(panorama)
    assert len(panorama["symbols"]) == 3
    for symbol in panorama["symbols"]:
        assert symbol["mark"]["markPrice"]
        assert set(symbol["regimes"]) == set(FRAMES)
        assert isinstance(symbol["quote"]["spread_bps"], str)
    for frame in FRAMES:
        response = client.get(
            "/v1/bars", params={"symbol": "BTCUSDT", "frame": frame, "limit": 3}, headers=pub
        ).json()
        envelope(response)
        assert len(response["bars"]) == 3
        assert all(
            b["end_ms"] <= response["cutoff_ms"] and isinstance(b["volume"], str)
            for b in response["bars"]
        )
        assert_no_float(response)
    opportunities = client.get("/v1/opportunities", headers=pub).json()
    envelope(opportunities)
    assert opportunities["opportunities"][0]["revision"] == 1
    detail = client.get(f"/v1/opportunities/{EP}", headers=private).json()
    envelope(detail)
    assert detail["opportunity"]["geometry"]["entry_low"] == "100"
    assert detail["opportunity"]["watchlist"] == "WATCH"
    assert "private-principal" not in json.dumps(detail) and "secret note" not in json.dumps(detail)
    # Single-owner lean auth grants full personal access (including watchlist)
    owner_detail = client.get(f"/v1/opportunities/{EP}", headers=pub).json()
    assert owner_detail["opportunity"]["watchlist_linked"]
    assert owner_detail["opportunity"]["watchlist"] == "WATCH"
    r = client.get("/v1/risk", headers=private).json()
    envelope(r)
    assert r["positions"][0]["symbol"] == "XRPUSDT" and r["positions"][0]["off_universe"]
    assert r["positions"][0]["protection_status"] == "EXCHANGE_PROTECTED"
    assert r["fixed_r"]["per_trade_budget_usdt"] == "20"
    assert "private-order-id" not in json.dumps(r)
    incident = client.get("/v1/incidents", headers=pub).json()
    envelope(incident)
    assert incident["incidents"][0]["provider_ack"]
    assert incident["incidents"][0]["acknowledgment_status"] == "UNKNOWN"
    assert "private-digest" not in json.dumps(incident)
    ops = client.get("/v1/ops", headers=pub).json()
    envelope(ops)
    assert ops["radar"]["cycles"] == 1 and ops["guardian"]["cycles"] == 1
    for data in (health, panorama, opportunities, detail, r, incident, ops):
        assert_no_float(data)
        assert str(config.state_root) not in json.dumps(data)
    assert hashes(config) == before
    assert app.state.store.receipts("any", 1) == ()


@pytest.mark.parametrize(
    "origin", ["https://localhost", "capacitor://localhost", "http://localhost:5173"]
)
def test_cors_allowed(env, origin):
    _, _, _, client, pub, _ = env
    headers = {
        "Origin": origin,
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "Authorization, Content-Type, Last-Event-ID, X-Idempotency-Key",
    }
    response = client.options("/v1/events", headers=headers)
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == origin
    assert "origin" in response.headers["vary"].lower()
    assert "last-event-id" in response.headers["access-control-allow-headers"].lower()
    r = client.get("/v1/market", headers=pub | {"Origin": origin})
    assert r.headers["access-control-allow-origin"] == origin


@pytest.mark.parametrize("origin", ["*", "https://evil.invalid", "null"])
def test_cors_non_allowlisted_no_acao_header(env, origin):
    _, _, _, client, pub, _ = env
    preflight = client.options(
        "/v1/events", headers={"Origin": origin, "Access-Control-Request-Method": "GET"}
    )
    assert "access-control-allow-origin" not in preflight.headers
    resp = client.get("/v1/market", headers=pub | {"Origin": origin})
    assert resp.status_code == 200
    assert "access-control-allow-origin" not in resp.headers


def test_auth_loopback_bearer_query_expiry_revocation(env):
    config, clock, app, client, pub, private = env
    # Frictionless LOCAL_LOOPBACK when api_token is None and bind == 127.0.0.1
    assert client.get("/v1/market").status_code == 200
    assert client.get("/v1/risk").status_code == 200
    assert client.get("/v1/market?token=synthetic", headers=pub).status_code == 401
    # Optional api_token enforces constant-time Bearer auth when configured
    tok_app = create_app(replace(config, api_token="my-personal-key"), now=lambda: clock[0])
    tok_client = TestClient(tok_app)
    assert tok_client.get("/v1/market").status_code == 401
    assert (
        tok_client.get("/v1/market", headers={"Authorization": "Bearer wrong"}).status_code == 401
    )
    assert (
        tok_client.get(
            "/v1/market", headers={"Authorization": "Bearer my-personal-key"}
        ).status_code
        == 200
    )
    # Persistent personal tokens (no forced 24h cap) and optional expiry/revocation
    persistent = app.state.store.issue("personal-phone", now_ms=clock[0])
    assert (
        client.get("/v1/market", headers={"Authorization": f"Bearer {persistent}"}).status_code
        == 200
    )
    token = app.state.store.issue("short", ["public_read"], clock[0] + 1, now_ms=clock[0])
    clock[0] += 2
    assert client.get("/v1/market", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    app.state.store.revoke_device("public")
    revoked = client.get("/v1/market", headers=pub)
    assert revoked.status_code == 401
    envelope(revoked.json(), "REVOKED")
    app.state.store.revoke(private["Authorization"].split()[1])
    assert client.get("/v1/risk", headers=private).json()["freshness_status"] == "REVOKED"
    with sqlite3.connect(config.terminal_db) as db:
        assert db.execute("PRAGMA application_id").fetchone()[0] == APP_ID
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert (
            db.execute("SELECT count(*) FROM tokens WHERE token_hash=?", (token,)).fetchone()[0]
            == 0
        )


def test_missing_stale_unavailable(env):
    config, clock, _app, client, pub, private = env
    clock[0] += 61_000
    envelope(client.get("/v1/risk", headers=private).json(), "STALE")
    clock[0] += 900_000
    envelope(client.get("/v1/market", headers=pub).json(), "STALE")
    # Without enterprise private_approval_expires_ms ceremony, aged local snapshot remains STALE (not REVOKED)
    envelope(client.get("/v1/risk", headers=private).json(), "STALE")
    config.domain("decision").unlink()
    config.domain("workspace_state").unlink()
    config.domain("market_evidence").unlink()
    envelope(client.get("/v1/opportunities", headers=pub).json(), "UNAVAILABLE")
    envelope(client.get(f"/v1/opportunities/{EP}", headers=pub).json(), "UNAVAILABLE")
    envelope(client.get("/v1/incidents", headers=pub).json(), "UNAVAILABLE")
    data = client.get("/v1/bars?symbol=BTCUSDT&frame=5m", headers=pub).json()
    envelope(data, "UNAVAILABLE")
    assert data["bars"] == [] and data["cutoff_ms"] is None


def test_unreadable_wrong_identity_and_fixture_rejection(env):
    config, clock, _, client, pub, _ = env
    prod = create_app(replace(config, allow_fixture_market=False), now=lambda: clock[0])
    other = TestClient(prod)
    envelope(other.get("/v1/market", headers=pub).json(), "UNAVAILABLE")
    with sqlite3.connect(config.domain("radar_ops")) as db:
        db.execute("PRAGMA application_id=99")
    assert client.get("/v1/health").json()["databases"]["radar_ops"]["status"] == "UNAVAILABLE"
    config.domain("market_evidence").write_bytes(b"not sqlite")
    envelope(client.get("/v1/market", headers=pub).json(), "UNAVAILABLE")


def test_config_and_validation(env):
    config, _, _, client, pub, _ = env
    with pytest.raises(ValueError):
        Config(config.state_root, bind="0.0.0.0")
    with pytest.raises(ValueError):
        Config(config.state_root, origins=("*",))
    assert client.get("/v1/bars?symbol=BTCUSDT&frame=5m&limit=501", headers=pub).status_code == 422
    assert client.get("/v1/bars?symbol=BTCUSDT&frame=2m", headers=pub).status_code == 422
    assert client.get("/v1/bars?symbol=LINKUSDT&frame=5m", headers=pub).status_code == 422


def preview_body():
    return {
        "intent_id": "fixture-intent",
        "revision": 2,
        "symbol": "BTCUSDT",
        "side": "BUY",
        "order_type": "LIMIT",
        "quantity": "1.237",
        "limit_price": "100.027",
        "sl_price": "90.013",
        "tp_targets": [
            {"price": "115.023", "fraction": "0.5"},
            {"price": "120.039", "fraction": "0.5"},
        ],
        "rules": {"tick_size": "0.01", "step_size": "0.01", "min_qty": "0.01", "max_qty": "100"},
    }


@pytest.mark.parametrize(
    "side,order_type,invalid",
    [
        ("BUY", "LIMIT", False),
        ("SELL", "LIMIT", False),
        ("BUY", "MARKET", False),
        ("BUY", "LIMIT", True),
    ],
)
def test_trade_preview_core_parity(env, side, order_type, invalid):
    config, _, _, client, pub, _ = env
    before = hashes(config) | {
        "terminal": hashlib.sha256(config.terminal_db.read_bytes()).hexdigest()
    }
    data = preview_body()
    data.update(side=side, order_type=order_type)
    if side == "SELL":
        data.update(
            sl_price="110.013",
            tp_targets=[
                {"price": "90.027", "fraction": "0.5"},
                {"price": "85.024", "fraction": "0.5"},
            ],
        )
    if order_type == "MARKET":
        data["reference_price"] = data.pop("limit_price")
    if invalid:
        data["sl_price"] = "120"
    ref = data.get("limit_price") or data.get("reference_price")
    expected = plan_trade(
        intent_id=data["intent_id"],
        revision=data["revision"],
        account_scope="preview",
        symbol=data["symbol"],
        action="OPEN_POSITION",
        side=side,
        order_type=order_type,
        quantity=data["quantity"],
        rules=SymbolTradingRulesV1(symbol=data["symbol"], **data["rules"]),
        price=data.get("limit_price"),
        reference_price=ref,
        sl_price=data["sl_price"],
        tp_targets=data["tp_targets"],
    )
    response = client.post("/v1/trade/preview", headers=pub, json=data)
    assert response.status_code == 200
    result = response.json()
    envelope(result)
    for key in ("legs", "plan_sha256", "estimated_fee", "valid", "rejection_reasons"):
        assert result[key] == expected.to_dict()[key]
    assert (
        result["estimated_net_rr"] is None
        if invalid
        else isinstance(result["estimated_net_rr"], str)
    )
    assert_no_float(result)
    assert before == hashes(config) | {
        "terminal": hashlib.sha256(config.terminal_db.read_bytes()).hexdigest()
    }


def test_fixed_r_private_and_invalid_financial_input(env):
    _, _, _, client, pub, private = env
    data = preview_body()
    data.update(
        use_account=True,
        risk_pct="0.02",
        leverage="3",
        maintenance_margin_rate="0.005",
        quantity=None,
    )
    result = client.post("/v1/trade/preview", headers=private, json=data).json()
    assert result["sizing"]["status"] == "OK", result
    assert result["valid"]
    assert result["sizing"]["included_position_symbols"] == ["XRPUSDT"]
    data = preview_body()
    data["quantity"] = 1.25
    assert client.post("/v1/trade/preview", headers=pub, json=data).status_code == 422


def test_cached_publication_rechecks_receipts_and_clock(env):
    config, clock, _, client, pub, _ = env
    response = client.get("/v1/market", headers=pub | {"Accept-Encoding": "gzip"})
    assert response.headers["content-encoding"] == "gzip"
    envelope(response.json())
    assert response.json() == client.get("/v1/market", headers=pub).json()
    clock[0] += 1_000_000
    envelope(client.get("/v1/market", headers=pub).json(), "STALE")
    # A publication SHA alone does not protect mutable receipt rows.
    with sqlite3.connect(config.domain("market_evidence")) as db:
        db.execute("UPDATE debits SET raw=NULL")
    db.close()
    envelope(client.get("/v1/market", headers=pub).json(), "UNAVAILABLE")
    assert client.get("/v1/bars?symbol=BTCUSDT&frame=1h", headers=pub).json()["bars"] == []
