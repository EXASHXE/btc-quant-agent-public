"""Installed CLI, authorization, real TLS/proxy collection, and reader compatibility."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import json
import os
import sqlite3
import sys

import pytest

from quant_core.admission import CausalAdapter
from quant_core.cli import evaluate, offline_scope
from quant_core.collector import ORIGIN_FIXTURE, collect
from quant_core.fixtures import FixtureClock, FixtureTransport
from quant_core.model import DecisionError, digest, encode
from quant_core.reader import CoreJournalReader
from quant_transport.budget import BudgetLedger
from quant_transport.clock import TIMING_MODEL
from quant_transport.routes import DEPTH, FUNDING, HOST, INSTRUMENTS, KLINES, MARK, OI, OI_HISTORY, QUOTE, TICKER, TIME

from loopback import certificates, serve_proxy, serve_venue
from support import CLI, TESTS, cli, fresh_dir, scope_document, via_pty, write_scope


@pytest.fixture(scope="session")
def pki(tmp_path_factory):
    return certificates(tmp_path_factory.mktemp("loopback-pki"))


def worker(path, state, *flags, python=sys.executable):
    return [str(python), "-B", str(TESTS / "qa_scan_worker.py"), str(path), str(state), *map(str, flags)]


def result_from_pty(result):
    code, output, token = result
    assert code == 0, output
    assert token is not None
    return json.loads(output.strip().splitlines()[-1])


def test_rehearsal_and_default_deny():
    assert cli("doctor")["unsigned_get_routes"] == 10
    preview = cli("scan")
    assert preview["mode"] == "OFFLINE_REHEARSAL" and preview["attempts"] == preview["cards"] == 0
    assert "LIVE_SCOPE_AND_FIXED_STATE_REQUIRED" in cli("scan", "--live", ok=False)
    assert "FOREGROUND_TTY_REQUIRED" in cli("scan", "--live", "--scope", "/nonexistent", ok=False)
    assert "SCOPE_REQUIRES_LIVE_FLAG" in cli("scan", "--scope", "/nonexistent", ok=False)
    assert "YES_REQUIRES_LIVE_STAGE" in cli("scan", "--yes", ok=False)
    assert preview["planned_gets"] == 39


@pytest.mark.parametrize("name", ["QUANT_LIVE", "B5_ENABLED", "QUANT_YES", "SSLKEYLOGFILE"])
def test_hostile_environment_does_not_activate(name):
    error = cli("scan", ok=False, env={**os.environ, name: "1"})
    assert "TLS_KEY_LOG_FORBIDDEN" in error if name == "SSLKEYLOGFILE" else "LIVE_ENVIRONMENT_SWITCH_FORBIDDEN" in error


@pytest.mark.parametrize("fault, reason", [
    ("symlink", "PROTECTED_SCOPE_OPEN_FAILED"),
    ("mode", "PROTECTED_SCOPE_PERMISSIONS"),
    ("link", "PROTECTED_SCOPE_PERMISSIONS"),
    ("dir-mode", "PRIVATE_DIRECTORY_PERMISSIONS"),
    ("ancestor-symlink", "PROTECTED_DIRECTORY_OPEN_FAILED"),
    ("git", "SCOPE_INSIDE_GIT_CHECKOUT"),
    ("expired", "SCOPE_INACTIVE"),
    ("ttl", "INVALID_SCOPE_TTL"),
    ("duplicate", "DUPLICATE_JSON_KEY"),
    ("nan", "NONFINITE_JSON"),
    ("proxy-host", "LOCAL_PROXY_URI_FORBIDDEN"),
    ("proxy-credentials", "LOCAL_PROXY_URI_FORBIDDEN"),
    ("ambient-proxy", "AMBIENT_PROXY_CONFLICT"),
    ("zero-funding", "INVALID_FUNDING_DEBIT"),
    ("ungrounded-official", "OFFICIAL_FUNDING_EVIDENCE_REQUIRED"),
])
def test_scope_preflight_rejects_before_any_connect(tmp_path, pki, fault, reason):
    ca, _ = pki
    vault = fresh_dir(tmp_path, "scope")
    state = fresh_dir(tmp_path, "state")
    env = os.environ.copy()
    with serve_proxy(0, reply=b"HTTP/1.1 502 Unreachable\r\n\r\n") as proxy:
        data = scope_document(ca, proxy.server_address[1])
        if fault == "expired":
            data["expires_ms"] = data["not_before_ms"] + 1
        if fault == "ttl":
            data["expires_ms"] = data["not_before_ms"] + 86_400_001
        if fault == "proxy-host":
            data["transport_profile"]["proxy_uri"] = "http://localhost:3128"
        if fault == "proxy-credentials":
            data["transport_profile"]["proxy_uri"] = "http://user@127.0.0.1:3128"
        if fault == "ambient-proxy":
            env["HTTPS_PROXY"] = "http://127.0.0.1:1024"
        if fault == "zero-funding":
            data["funding_weight_policy"]["assumed_debit_d"] = 0
        if fault == "ungrounded-official":
            data["funding_weight_policy"].update(provenance="OFFICIAL_VENDOR_DOCUMENTED_WEIGHT", owner_policy_note=None)
        path = write_scope(vault / "scope.json", data, 0o644 if fault == "mode" else 0o600)
        if fault == "symlink":
            alias = vault / "alias.json"
            alias.symlink_to(path.name)
            path = alias
        if fault == "link":
            os.link(path, vault / "second.json")
        if fault == "dir-mode":
            vault.chmod(0o755)
        if fault == "ancestor-symlink":
            alias = tmp_path / "vault-alias"
            alias.symlink_to(vault, target_is_directory=True)
            path = alias / path.name
        if fault == "git":
            (tmp_path / ".git").mkdir()
        if fault == "duplicate":
            path.write_text(path.read_text()[:-1] + ', "schema":"PERSONAL_SCOPE_V1"}')
        if fault == "nan":
            path.write_text(path.read_text()[:-1] + ', "bad":NaN}')
        code, output, token = via_pty([str(CLI), "scan", "--live", "--scope", str(path)], env=env)
        assert code != 0 and reason in output and token is None, output
        assert proxy.records == [] and list(state.iterdir()) == []


def test_pty_exact_token_is_fresh_and_no_sockets_on_wrong_answer(tmp_path, pki):
    ca, _ = pki
    scope = fresh_dir(tmp_path, "scope")
    state = fresh_dir(tmp_path, "state")
    with serve_proxy(0, reply=b"HTTP/1.1 502 Bad Gateway\r\n\r\n") as proxy:
        path = write_scope(scope / "scope.json", scope_document(ca, proxy.server_address[1]))
        args = worker(path, state, "--auth-only")
        rejected, text, first = via_pty(args, answer="wrong")
        assert rejected != 0 and "CONFIRMATION_MISMATCH" in text and first is not None
        accepted, text, second = via_pty(args)
        assert accepted == 0 and second != first and "CONFIRMED" in text
        for required in [HOST, "S3_PLAN_A", "EXPLICIT_LOCAL_PROXY", "fixture-run", "240",
                         sha256(path.read_bytes()).hexdigest(), "Expires"]:
            assert required in text
        assert proxy.records == [] and list(state.iterdir()) == []
        print("PTY blank/noninteractive and wrong answers denied, exact fresh confirmation accepted")


@pytest.mark.parametrize(("stage", "count", "delayed", "tls12"),
                         [("S2_CANARY", 2, False, True), ("S3_PLAN_A", 39, True, False)])
def test_loopback_proxy_stages_and_h1_replay(tmp_path, pki, stage, count, delayed, tls12):
    ca, leaves = pki
    scope = fresh_dir(tmp_path, "scope")
    state = fresh_dir(tmp_path, "state")
    with serve_venue(leaves["good"], delay=delayed, tls12=tls12) as venue:
        with serve_proxy(venue.server_address[1]) as proxy:
            path = write_scope(scope / "scope.json", scope_document(ca, proxy.server_address[1], stage=stage))
            result = result_from_pty(via_pty(worker(path, state)))
            assert len(proxy.records) == len(venue.records) == result["attempts"] == count
            assert proxy.records == [f"CONNECT {HOST}:443 HTTP/1.1\r\nHost: {HOST}:443\r\n\r\n"] * count
            assert venue.snis == [HOST] * count
            venue_runs = venue.records.copy()
    with sqlite3.connect(state / "market_evidence.sqlite") as conn:
        replies = [json.loads(row[0]) for row in conn.execute("SELECT response FROM debits ORDER BY id")]
        assert {r["tls"]["tls_version"] for r in replies} == {"TLSv1.2" if tls12 else "TLSv1.3"}
    assert result["retry"] == 0
    assert result["lane"] == "SYNTHETIC_QA_ONLY"
    assert result["total_weight"] == sum(row["weight"] for row in venue_runs)
    if stage == "S2_CANARY":
        assert [r["route"] for r in venue_runs] == [TIME, INSTRUMENTS]
        assert result["cards"] == 0 and result["market_status"] == "NOT_EVALUATED"
        assert not (state / "decision.sqlite").exists()
        return

    expected = [TIME, INSTRUMENTS] + [KLINES] * 15
    expected += [r for r in (FUNDING, OI_HISTORY, TICKER, OI, MARK, DEPTH, QUOTE) for _ in range(3)]
    assert [r["route"] for r in venue_runs] == expected + [TIME]
    assert 8_000 <= result["scan_elapsed_ms"] < TIMING_MODEL.scan_timeout_ms
    assert result["cards"] == 3 and result["market_status"] == "EVALUATED"
    assert all(0 <= age <= TIMING_MODEL.fast_freshness_ms for ages in result["fast_age_ms"].values() for age in ages.values())
    adapter = CausalAdapter(state / "market_evidence.sqlite")
    assert 15_000 <= adapter.read("BTCUSDT").context["oi"]["age_ms"] <= 30_000
    assert adapter.read("BTCUSDT").context["funding"]["values"]["rows"][-1]["markPrice"] is None
    assert cli("replay", "--state", state)["status"] == "REPLAY_MATCH"
    cards = cli("cards", "--state", state)
    assert len(cards) == 3 and cli("inspect", "--card-id", cards[0]["card_id"], "--state", state) == cards[0]
    with sqlite3.connect(state / "decision.sqlite") as conn:
        assert conn.execute("PRAGMA application_id").fetchone()[0] == 0x51423244
    from quant_hermes_feishu_h1.journal_reader import ApprovedJournalRegistry, ApprovedJournalSource
    verified, _ = ApprovedJournalRegistry([ApprovedJournalSource("phase01-loopback", state / "decision.sqlite")]).load_all_verified_cards()
    assert {item.card_id for item in verified} == set(result["card_ids"])
    print("Timing benchmark", json.dumps({"scan_ms": result["scan_elapsed_ms"], "fast_age_ms": result["fast_age_ms"],
                                          "oi_age_ms": adapter.read("BTCUSDT").context["oi"]["age_ms"],
                                          "delays_ms": [row["delay_ms"] for row in venue_runs]}))
    print("H1 compatibility verified", len(verified), "B2 V1 cards")


@pytest.mark.parametrize(("fault", "code"), [
    ("wrong-san", "TLS_OR_WIRE_FAILURE"), ("rogue-ca", "TLS_OR_WIRE_FAILURE"),
    ("wrong-sni", "TLS_OR_WIRE_FAILURE"), ("ca-pin", "CA_BUNDLE_PIN_MISMATCH"),
    ("proxy-407", "PROXY_CONNECT_REFUSED"), ("proxy-502", "PROXY_CONNECT_REFUSED"),
    ("proxy-302", "PROXY_CONNECT_REFUSED"), ("proxy-truncated", "PROXY_CONNECT_TRUNCATED"),
    ("proxy-oversize", "PROXY_CONNECT_HEADER_TOO_LARGE"),
    ("venue-429", "VENUE_COOLDOWN"), ("venue-451", "STICKY_VENUE_STOP"),
    ("venue-403", "STICKY_VENUE_STOP"), ("venue-418", "STICKY_VENUE_STOP"),
    ("venue-302", "VENUE_HTTP_STATUS"),
])
def test_wire_and_terminal_failures_have_zero_retries_and_no_publications(tmp_path, pki, fault, code):
    ca, leaves = pki
    scope = fresh_dir(tmp_path, "scope")
    state = fresh_dir(tmp_path, "state")
    status = int(fault.split("-")[1]) if fault.startswith("venue-") else 200
    leaf = "wrong" if fault == "wrong-san" else "rogue" if fault == "rogue-ca" else "good"
    expected_sni = "different.invalid" if fault == "wrong-sni" else HOST
    raw = None
    if fault.startswith("proxy-"):
        if fault == "proxy-truncated":
            raw = b"HTTP/1.1 200 truncated\r\n"
        elif fault == "proxy-oversize":
            raw = b"HTTP/1.1 200 OK\r\nX-Long: " + b"a" * 9000 + b"\r\n\r\n"
        else:
            raw = b"HTTP/1.1 " + fault.split("-")[1].encode() + b" rejected\r\n\r\n"
    with serve_venue(leaves[leaf], status=status, expected_sni=expected_sni) as venue:
        with serve_proxy(venue.server_address[1], reply=raw) as proxy:
            doc = scope_document(ca, proxy.server_address[1], stage="S2_CANARY")
            if fault == "ca-pin":
                doc["ca_bundle_sha256"] = "1" * 64
            path = write_scope(scope / "scope.json", doc)
            result, output, token = via_pty(worker(path, state))
            assert result != 0 and token is not None and code in output, output
            assert len(proxy.records) == (0 if fault == "ca-pin" else 1)
            assert len(venue.records) <= 1
    if (state / "market_evidence.sqlite").exists():
        with sqlite3.connect(state / "market_evidence.sqlite") as conn:
            assert conn.execute("SELECT count(*) FROM publications").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM debits").fetchone()[0] <= 1


def test_direct_rotates_global_logical_peers_without_capabilities(tmp_path, pki):
    ca, leaves = pki
    state, scope = (fresh_dir(tmp_path, name) for name in ("state", "scope"))
    with serve_venue(leaves["good"]) as venue:
        path = write_scope(scope / "scope.json", scope_document(ca, stage="S2_CANARY"))
        args = ["/usr/bin/setpriv", "--bounding-set=-all", "--inh-caps=-all", "--ambient-caps=-all", "--no-new-privs",
                *worker(path, state, "--loopback-direct-port", venue.server_address[1])]
        result = result_from_pty(via_pty(args))
        assert result["attempts"] == 2 and result["cards"] == 0
        assert result["simulated_cdn_peers"] == ["1.1.1.1", "8.8.8.8"]
        assert result["euid"] == os.geteuid() and int(result["cap_eff"], 16) == 0
        assert [r["route"] for r in venue.records] == [TIME, INSTRUMENTS]
    print("DIRECT simulated CDN rotation", result["simulated_cdn_peers"],
          "UID", result["euid"], "CapEff", result["cap_eff"])


def _fixture_scan(state, n):
    clock = FixtureClock(1_735_689_720_000 + n * 300_000)
    ledger = BudgetLedger(state / "market_evidence.sqlite", clock=clock, boot="test")
    publication = collect(ledger, offline_scope("S3_PLAN_A", clock), FixtureTransport(clock), origin=ORIGIN_FIXTURE)
    return publication


def test_prefix_truncation_and_post_publication_admission(tmp_path):
    state = fresh_dir(tmp_path, "state")
    first = _fixture_scan(state, 0)
    source = CausalAdapter(state / "market_evidence.sqlite")
    prefix = source.read("BTCUSDT")
    with pytest.raises(DecisionError, match="NO_DURABLE_PUBLICATION_AS_OF"):
        source.read("BTCUSDT", as_of_ms=first["as_of_ms"] - 1)
    _fixture_scan(state, 1)
    assert source.read("BTCUSDT", as_of_ms=first["as_of_ms"]) == prefix
    assert source.read("BTCUSDT").evaluated_ms > prefix.evaluated_ms
    assert all(candle.end_ms + 2000 <= prefix.cutoff_ms for candles in prefix.bars.values() for candle in candles)
    evaluate(state, first["scan"])
    assert cli("replay", "--state", state)["status"] == "REPLAY_MATCH"


@pytest.mark.parametrize("tamper", ["card-rehash", "event-middle", "truncate"])
def test_reader_incremental_verified_matches_full_and_fails_closed(tmp_path, tamper):
    state = fresh_dir(tmp_path, "state")
    first = _fixture_scan(state, 0)
    evaluate(state, first["scan"])
    path = state / "decision.sqlite"
    reader = CoreJournalReader(path)
    first_events = reader.events()
    assert len(first_events) > 0
    second = _fixture_scan(state, 1)
    evaluate(state, second["scan"])
    updated = reader.cards()
    inspected = reader.last_verified_events
    full = CoreJournalReader(path)
    assert updated == full.cards()
    assert full.last_verified_events > inspected > 0
    assert inspected == full.last_verified_events - len(first_events)
    assert reader.events() == full.events() and reader.last_verified_events == 0
    with sqlite3.connect(path) as conn:
        if tamper == "card-rehash":
            trigger = conn.execute("SELECT sql FROM sqlite_schema WHERE name='lock_cards_UPDATE'").fetchone()[0]
            conn.execute("DROP TRIGGER lock_cards_UPDATE")
            card_id, payload = conn.execute("SELECT id,payload FROM cards ORDER BY as_of LIMIT 1").fetchone()
            value = json.loads(payload)
            value["reasons"].append("TAMPERED")
            conn.execute("UPDATE cards SET payload=?,payload_sha=? WHERE id=?", (encode(value), digest(value), card_id))
        else:
            operation = "DELETE" if tamper == "truncate" else "UPDATE"
            trigger = conn.execute("SELECT sql FROM sqlite_schema WHERE name=?",
                                   ("lock_events_" + operation,)).fetchone()[0]
            conn.execute("DROP TRIGGER lock_events_" + operation)
            if tamper == "truncate":
                conn.execute("DELETE FROM events WHERE seq=(SELECT MAX(seq) FROM events)")
            else:
                conn.execute("UPDATE events SET payload='{}' WHERE seq=2")
        conn.execute(trigger)
    with pytest.raises(DecisionError, match="JOURNAL_"):
        reader.cards()
