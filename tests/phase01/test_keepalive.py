"""Loopback verification of HTTP/1.1 connection ownership and framing."""

import select
import socketserver
import ssl
import time

import pytest

from loopback import running, serve_proxy, serve_venue
from quant_core import collector
from quant_transport.budget import BudgetLedger
from quant_transport.clock import SystemClock, TIMING_MODEL
from quant_transport.routes import HOST, TIME, Request, SourceBlocked
from quant_transport.scope import Scope, confirm_personal
from quant_transport.transport_v3 import TransportV3
from support import fresh_dir, scope_document, write_scope
from test_runtime import pki


OK = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nX-MBX-USED-WEIGHT-1M: 1\r\n"
FIXED = OK + b"Content-Length: 2\r\n\r\n{}"
CHUNKED = OK + b"Transfer-Encoding: chunked\r\n\r\n2\r\n{\x22\r\n5\r\nx\x22:1}\r\n0\r\nX-Test: trailer\r\n\r\n"
NON_200 = b"HTTP/1.1 503 Unavailable\r\nContent-Length: 2\r\n\r\n{}"


def scripted_venue(leaf, replies, *, disconnect_after=()):
    """Send small scripted responses, recording full request headers and SNI."""
    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            while line := self.rfile.readline():
                headers = []
                while (header := self.rfile.readline()) not in (b"", b"\r\n"):
                    headers.append(header)
                self.server.requests.append(line + b"".join(headers))
                index = len(self.server.requests) - 1
                self.wfile.write(replies[index])
                if index in disconnect_after:
                    return

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.requests, server.snis = [], []
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*leaf)
    context.sni_callback = lambda _socket, server_name, _context: server.snis.append(server_name)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    return running(server)


def scan_transport(tmp_path, ca, proxy):
    state = fresh_dir(tmp_path, "state")
    scope_path = write_scope(state / "scope.json", scope_document(ca, proxy.server_address[1]))
    clock = SystemClock()
    scope = Scope.load(str(scope_path), clock.sample().wall_ms)
    ledger = BudgetLedger(state / "market_evidence.sqlite", clock=clock)
    return scope, ledger, TransportV3(confirm_personal(scope, yes=True))


def exchange(wire, ledger, scope, scan):
    spend = ledger.reserve(scan, scope, Request(TIME, {}))
    reply = wire.send(spend, time.monotonic() + 10)
    ledger.receive(spend, reply, ledger.clock.sample())
    return reply


def assert_closed(wire):
    assert wire._conn is wire._tls is wire._proof is None


def test_keepalive_reuses_one_proxy_tunnel_and_tls_handshake(tmp_path, pki):
    ca, leaves = pki
    with scripted_venue(leaves["good"], [FIXED, CHUNKED, FIXED]) as venue, serve_proxy(
        venue.server_address[1]
    ) as proxy:
        scope, ledger, transport = scan_transport(tmp_path, ca, proxy)
        scan = ledger.claim(scope, collector.ORIGIN_LOOPBACK)
        with transport as wire:
            first, second, third = (exchange(wire, ledger, scope, scan) for _ in range(3))
            assert (first.body, second.body, third.body) == (b"{}", b'{"x":1}', b"{}")
            assert first.tls == second.tls == third.tls
            assert first.tls is not second.tls
            assert wire._tls is not None
            assert len(venue.requests) == 3
            assert venue.snis == [HOST] and len(proxy.records) == 1
            assert all(b"Connection: keep-alive\r\n" in request for request in venue.requests)
        assert_closed(transport)


@pytest.mark.parametrize(("first_reply", "server_closes"), [
    (OK + b"Content-Length: 2\r\nConnection: Keep-Alive, cLoSe\r\n\r\n{}", False),
    (OK + b"\r\n{}", True),
    (NON_200, False),
], ids=["connection-close", "eof-framing", "non-200"])
def test_terminal_response_disposes_tunnel_before_next_request(tmp_path, pki, first_reply, server_closes):
    ca, leaves = pki
    with scripted_venue(leaves["good"], [first_reply, FIXED], disconnect_after=(0,) if server_closes else ()) as venue:
        with serve_proxy(venue.server_address[1]) as proxy:
            scope, ledger, transport = scan_transport(tmp_path, ca, proxy)
            scan = ledger.claim(scope, collector.ORIGIN_LOOPBACK)
            with transport as wire:
                if first_reply == NON_200:
                    with pytest.raises(SourceBlocked, match="^VENUE_HTTP_STATUS$"):
                        exchange(wire, ledger, scope, scan)
                else:
                    assert exchange(wire, ledger, scope, scan).body == b"{}"
                assert_closed(wire)
                assert exchange(wire, ledger, scope, scan).body == b"{}"
                assert len(venue.requests) == 2 and venue.snis == [HOST, HOST] and len(proxy.records) == 2


def test_peer_fin_discards_old_tunnel_before_sending(tmp_path, pki):
    ca, leaves = pki
    with scripted_venue(leaves["good"], [FIXED, FIXED], disconnect_after=(0,)) as venue, serve_proxy(
        venue.server_address[1]
    ) as proxy:
        scope, ledger, transport = scan_transport(tmp_path, ca, proxy)
        scan = ledger.claim(scope, collector.ORIGIN_LOOPBACK)
        with transport as wire:
            assert exchange(wire, ledger, scope, scan).body == b"{}"
            closed = select.poll()
            closed.register(wire._tls, select.POLLRDHUP)
            assert any(events & select.POLLRDHUP for _, events in closed.poll(2000))
            assert exchange(wire, ledger, scope, scan).body == b"{}"
            assert len(venue.requests) == 2 and venue.snis == [HOST, HOST] and len(proxy.records) == 2


def test_truncated_body_after_reuse_closes_without_retry(tmp_path, pki):
    ca, leaves = pki
    truncated = OK + b"Content-Length: 2\r\n\r\n{"
    with scripted_venue(leaves["good"], [FIXED, truncated], disconnect_after=(1,)) as venue, serve_proxy(
        venue.server_address[1]
    ) as proxy:
        scope, ledger, transport = scan_transport(tmp_path, ca, proxy)
        scan = ledger.claim(scope, collector.ORIGIN_LOOPBACK)
        with transport as wire:
            assert exchange(wire, ledger, scope, scan).body == b"{}"
            with pytest.raises(SourceBlocked, match="^TRUNCATED_HTTP_BODY$"):
                exchange(wire, ledger, scope, scan)
            assert_closed(wire)
            assert len(venue.requests) == 2 and venue.snis == [HOST] and len(proxy.records) == 1
            assert TIMING_MODEL.retry == 0


def test_extra_bytes_after_fixed_entity_close_connection(tmp_path, pki):
    ca, leaves = pki
    with scripted_venue(leaves["good"], [FIXED + b" "]) as venue, serve_proxy(venue.server_address[1]) as proxy:
        scope, ledger, transport = scan_transport(tmp_path, ca, proxy)
        scan = ledger.claim(scope, collector.ORIGIN_LOOPBACK)
        with transport as wire:
            with pytest.raises(SourceBlocked, match="^UNEXPECTED_HTTP_DATA$"):
                exchange(wire, ledger, scope, scan)
            assert_closed(wire)
            assert len(venue.requests) == 1 and len(proxy.records) == 1


@pytest.mark.parametrize("fail", [False, True], ids=["completed", "failed"])
def test_collect_closes_tunnel_at_scan_exit(tmp_path, pki, fail):
    ca, leaves = pki
    with serve_venue(leaves["good"], keep_alive=True) as venue, serve_proxy(venue.server_address[1]) as proxy:
        scope, ledger, wire = scan_transport(tmp_path, ca, proxy)
        if fail:
            with pytest.MonkeyPatch.context() as monkeypatch:
                def invalid_limits(_):
                    assert wire._tls is not None
                    raise SourceBlocked("INVALID_TEST_LIMITS")

                monkeypatch.setattr(collector, "initial_limits", invalid_limits)
                with pytest.raises(SourceBlocked, match="^INVALID_TEST_LIMITS$"):
                    collector.collect(ledger, scope, wire, origin=collector.ORIGIN_LOOPBACK)
            assert len(venue.records) == 2
        else:
            publication = collector.collect(ledger, scope, wire, origin=collector.ORIGIN_LOOPBACK)
            assert len(venue.records) == publication["attempts"] == 39
            assert publication["retry"] == 0
        assert_closed(wire)
        assert venue.snis == [HOST] and len(proxy.records) == 1
