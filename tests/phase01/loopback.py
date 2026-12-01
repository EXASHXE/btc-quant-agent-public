"""Real loopback HTTP CONNECT and TLS fixtures."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
import json
import select
import socket
import socketserver
import ssl
import subprocess
import threading
import time

from quant_core.fixtures import make_body
from quant_transport.routes import FUNDING, HOST, INSTRUMENTS, OI, OI_HISTORY, Request


def run_openssl(*args):
    subprocess.run(["/usr/bin/openssl", *map(str, args)], check=True, stdout=subprocess.DEVNULL,
                   stderr=subprocess.PIPE, timeout=15)


def certificates(folder):
    ca_key, ca_cert = folder / "ca.key", folder / "ca.pem"
    run_openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", ca_key,
                "-out", ca_cert, "-days", 3, "-subj", "/CN=Phase01 Loopback Test CA",
                "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign")
    leaves = {}
    for number, (name, san) in enumerate((("good", HOST), ("wrong", "wrong.invalid")), start=1):
        key, request, cert, cfg = (folder / (name + suffix) for suffix in (".key", ".csr", ".pem", ".ext"))
        cfg.write_text(f"basicConstraints=critical,CA:FALSE\nsubjectAltName=DNS:{san}\nextendedKeyUsage=serverAuth\n")
        run_openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", key,
                    "-out", request, "-subj", f"/CN={san}")
        run_openssl("x509", "-req", "-in", request, "-CA", ca_cert, "-CAkey", ca_key, "-set_serial", number,
                    "-out", cert, "-days", 2, "-extfile", cfg)
        leaves[name] = cert, key
    rogue_key, rogue_cert = folder / "rogue.key", folder / "rogue.pem"
    run_openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", rogue_key, "-out", rogue_cert,
                "-days", 2, "-subj", f"/CN={HOST}", "-addext", f"subjectAltName=DNS:{HOST}")
    leaves["rogue"] = rogue_cert, rogue_key
    return ca_cert, leaves


@contextmanager
def running(server):
    worker = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.02), daemon=True)
    worker.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        worker.join(5)


def serve_venue(leaf, *, delay=False, tls12=False, status=200, expected_sni=HOST, keep_alive=False):
    records, snis = [], []
    lock = threading.Lock()
    weight = 0
    # Keep the simulated venue away from a candle boundary without breaking
    # the accepted venue/local clock offset bound.
    wall = time.time_ns() // 1_000_000
    venue_offset = 150_000 - wall % 300_000

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_):
            pass

        def do_GET(self):
            nonlocal weight
            start = time.monotonic()
            url = urlsplit(self.path)
            request = Request(url.path, {
                name: int(value) if name in {"startTime", "endTime", "limit"} else value
                for name, value in parse_qsl(url.query, strict_parsing=True)
            })
            debit, target = request.validate(5)
            assert target.split(b" ")[1].decode() == self.path
            if delay:
                time.sleep(0.6 if request.route == INSTRUMENTS else (0.15, 0.2, 0.25)[len(records) % 3])
            now_ms = time.time_ns() // 1_000_000 + venue_offset
            if delay and request.route == OI:
                now_ms -= 15_000
            body = make_body(request.route, request.params, now_ms)
            if request.route == FUNDING:
                body[-1]["markPrice"] = ""
                if len(body) > 1:
                    body[-1]["fundingTime"] -= 15
            wire = json.dumps(body, separators=(",", ":")).encode()
            with lock:
                weight += debit
                records.append({"route": request.route, "params": dict(request.params), "weight": debit,
                                "delay_ms": round((time.monotonic() - start) * 1000)})
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(wire)))
            self.send_header("Connection", "keep-alive" if keep_alive else "close")
            if request.route != OI_HISTORY:
                self.send_header("X-MBX-USED-WEIGHT-1M", str(weight))
            if status == 429:
                self.send_header("Retry-After", "90")
            if status == 302:
                self.send_header("Location", "https://redirect.invalid/")
            self.end_headers()
            try:
                self.wfile.write(wire)
            except OSError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if tls12:
        context.maximum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(*leaf)

    def record_sni(_session, name, _context):
        snis.append(name)
        if name != expected_sni:
            return ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME
        return None

    context.sni_callback = record_sni
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.records, server.snis = records, snis
    return running(server)


def serve_proxy(port, *, reply=None):
    records = []

    class Proxy(socketserver.BaseRequestHandler):
        def handle(self):
            client = self.request
            client.settimeout(3)
            block = b""
            while not block.endswith(b"\r\n\r\n") and len(block) < 4096:
                part = client.recv(1)
                if not part:
                    return
                block += part
            records.append(block.decode("ascii", "strict"))
            if reply is not None:
                client.sendall(reply)
                return
            with socket.create_connection(("127.0.0.1", port), timeout=3) as venue:
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                pair = {client: venue, venue: client}
                while True:
                    readable, _, _ = select.select(list(pair), [], [], 3)
                    if not readable:
                        return
                    for src in readable:
                        try:
                            chunk = src.recv(65536)
                            if not chunk:
                                return
                            pair[src].sendall(chunk)
                        except OSError:
                            return

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Proxy)
    server.daemon_threads = True
    server.records = records
    return running(server)
