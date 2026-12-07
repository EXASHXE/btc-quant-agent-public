"""Reproducible offline V6 gallery browser QA runner (zero network, Python 3 stdlib CDP or Playwright).

Preflights browser/engine availability and explicitly reports BLOCKED (exit 2) when
missing instead of claiming pass. Keeps Playwright strictly outside the runtime wheel.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import urlopen

WIDTHS = (280, 320, 360, 390, 430)
THEMES = ("light", "dark")
SHOT_CASES = (
    "market_overview", "long_opportunity", "short_opportunity", "single_coin_inspection",
    "queued", "updated", "overview_15", "v6_center", "v6_detail_followed",
    "decision_journal", "risk_center_partial", "risk_center_unavailable",
    "guardian_incident_detail", "mtf_regime_full", "mtf_regime_conflict",
)
CHROME_GLOBS = (
    "/root/.cache/ms-playwright/chromium-*/chrome-linux64/chrome",
    "/root/.cache/puppeteer/chrome/*/chrome-linux64/chrome",
    "/root/.cache/puppeteer/chrome-headless-shell/*/chrome-headless-shell-linux64/chrome-headless-shell",
)
CHROME_ARGS = (
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-background-networking",
    "--disable-gpu",
    "--no-first-run",
    "--no-default-browser-check",
    "--host-resolver-rules=MAP * ~NOTFOUND",
)


def discover_chromium(explicit: str | None = None) -> Path | None:
    """Locate an existing local Chromium binary without downloading anything."""
    if explicit is not None:
        path = Path(explicit)
        return path if path.is_file() and os.access(path, os.X_OK) else None
    candidates: list[Path] = []
    if env_chrome := os.environ.get("QUANT_QA_CHROME"):
        candidates.append(Path(env_chrome))
    for pattern in CHROME_GLOBS:
        root = Path("/")
        candidates.extend(sorted(root.glob(pattern.lstrip("/")), reverse=True))
    for name in ("chromium", "chromium-browser", "google-chrome"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return path
    return None


def preflight(*, engine: str = "auto", chrome_path: str | None = None) -> dict:
    """Check browser binary and engine availability; never fabricate pass."""
    has_playwright = importlib.util.find_spec("playwright") is not None
    chrome = discover_chromium(chrome_path)
    missing: list[str] = []
    selected: str | None = None

    if engine == "playwright":
        if not has_playwright:
            missing.append("python package 'playwright' (see tests/qa/requirements-browser-qa.txt)")
        if chrome is None:
            missing.append("local Chromium binary (set --chrome or QUANT_QA_CHROME)")
        if not missing:
            selected = "playwright"
    elif engine == "cdp":
        if chrome is None:
            missing.append("local Chromium binary (set --chrome or QUANT_QA_CHROME)")
        else:
            selected = "cdp-local-chromium"
    else:  # auto
        if chrome is None:
            missing.append("local Chromium binary (set --chrome or QUANT_QA_CHROME)")
        elif has_playwright:
            selected = "playwright"
        else:
            selected = "cdp-local-chromium"

    chrome_version = None
    if chrome is not None:
        try:
            proc = subprocess.run(
                [str(chrome), "--version"],
                capture_output=True, text=True, timeout=5, check=False,
            )
            chrome_version = (proc.stdout or proc.stderr).strip() or None
        except OSError:
            chrome_version = None

    return {
        "status": "READY" if selected is not None else "BLOCKED",
        "requested_engine": engine,
        "selected_engine": selected,
        "playwright_installed": has_playwright,
        "chromium_path": str(chrome) if chrome is not None else None,
        "chromium_version": chrome_version,
        "missing": missing,
    }


class _CDPClient:
    """Minimal RFC 6455 WebSocket + Chrome DevTools Protocol client over 127.0.0.1."""

    def __init__(self, ws_url: str, *, timeout: float = 15.0):
        parsed = urlparse(ws_url)
        assert parsed.hostname == "127.0.0.1" and parsed.port is not None
        self._sock = socket.create_connection((parsed.hostname, parsed.port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = bytearray()
        self._next_id = 0
        self.events: list[dict] = []
        self._handshake(parsed.hostname, parsed.port, parsed.path + (f"?{parsed.query}" if parsed.query else ""))

    def _handshake(self, host: str, port: int, path: str) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(req)
        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise RuntimeError("CDP_WEBSOCKET_HANDSHAKE_EOF")
            self._buf.extend(chunk)
        head, rest = self._buf.split(b"\r\n\r\n", 1)
        self._buf = bytearray(rest)
        status_line = head.split(b"\r\n", 1)[0]
        if b"101" not in status_line:
            raise RuntimeError(f"CDP_WEBSOCKET_HANDSHAKE_FAILED: {status_line!r}")
        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if expected.encode("ascii") not in head:
            raise RuntimeError("CDP_WEBSOCKET_ACCEPT_MISMATCH")

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(65536, n - len(self._buf)))
            if not chunk:
                raise RuntimeError("CDP_WEBSOCKET_EOF")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, payload: bytes, opcode: int = 0x1) -> None:
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | opcode])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_message(self) -> dict:
        fragments: list[bytes] = []
        while True:
            b1, b2 = self._read_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else None
            data = self._read_exact(length)
            if mask is not None:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:
                raise RuntimeError("CDP_WEBSOCKET_CLOSED")
            if opcode == 0x9:  # ping -> pong
                self._send_frame(data, opcode=0xA)
                continue
            if opcode == 0xA:
                continue
            fragments.append(data)
            if fin:
                return json.loads(b"".join(fragments).decode("utf-8"))

    def call(self, method: str, params: dict | None = None, *, on_event=None) -> dict:
        self._next_id += 1
        req_id = self._next_id
        self._send_frame(json.dumps({"id": req_id, "method": method, "params": params or {}}).encode("utf-8"))
        while True:
            msg = self._recv_message()
            if "id" not in msg:
                self.events.append(msg)
                if on_event is not None:
                    on_event(msg)
                continue
            if msg["id"] == req_id:
                if "error" in msg:
                    raise RuntimeError(f"CDP error in {method}: {msg['error']}")
                return msg.get("result", {})

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


def _run_cdp(evidence_dir: Path, chrome: Path, cases: list[str], *, capture_shots: bool) -> tuple[list[dict], list[str]]:
    gallery_uri = (evidence_dir / "gallery.html").resolve().as_uri()
    rows: list[dict] = []
    failures: list[str] = []

    with tempfile.TemporaryDirectory(prefix="quant-v6-cdp-") as profile_dir:
        cmd = [
            str(chrome),
            "--headless=new",
            "--remote-debugging-port=0",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={profile_dir}",
            *CHROME_ARGS,
            "about:blank",
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            port_file = Path(profile_dir) / "DevToolsActivePort"
            deadline = time.monotonic() + 15.0
            while not port_file.is_file():
                if proc.poll() is not None:
                    err = proc.stderr.read() if proc.stderr else ""
                    raise RuntimeError(f"Chromium exited early ({proc.returncode}): {err[:400]}")
                if time.monotonic() > deadline:
                    raise RuntimeError("Timed out waiting for Chromium DevToolsActivePort")
                time.sleep(0.05)
            port = int(port_file.read_text().splitlines()[0].strip())

            ws_url = None
            while time.monotonic() < deadline:
                try:
                    with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as resp:
                        targets = json.loads(resp.read().decode("utf-8"))
                    page_target = next((t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
                    if page_target is not None:
                        ws_url = page_target["webSocketDebuggerUrl"]
                        break
                except OSError:
                    time.sleep(0.05)
            if ws_url is None:
                raise RuntimeError("Failed to locate Chromium page WebSocket target")

            cdp = _CDPClient(ws_url)
            try:
                def handle_event(ev: dict) -> None:
                    method = ev.get("method")
                    params = ev.get("params") or {}
                    if method == "Runtime.exceptionThrown":
                        details = params.get("exceptionDetails") or {}
                        failures.append(f"pageerror: {details.get('text') or details}")
                    elif method == "Network.requestWillBeSent":
                        url = (params.get("request") or {}).get("url", "")
                        if url and not url.startswith(("file:", "about:", "data:")):
                            failures.append(f"non-local request observed: {url}")

                cdp.call("Page.enable", on_event=handle_event)
                cdp.call("Runtime.enable", on_event=handle_event)
                cdp.call("Network.enable", on_event=handle_event)
                cdp.call("Network.setBlockedURLs", {"urls": ["http://*", "https://*", "ws://*", "wss://*"]}, on_event=handle_event)

                def eval_js(expr: str):
                    res = cdp.call(
                        "Runtime.evaluate",
                        {"expression": expr, "returnByValue": True, "awaitPromise": True},
                        on_event=handle_event,
                    )
                    if "exceptionDetails" in res:
                        raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
                    return res.get("result", {}).get("value")

                def goto_and_wait(url: str, *, width: int, height: int = 860, expected_cards: int = 1) -> None:
                    cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": width <= 480},
                        on_event=handle_event,
                    )
                    cdp.call("Page.navigate", {"url": url}, on_event=handle_event)
                    wait_deadline = time.monotonic() + 10.0
                    while time.monotonic() < wait_deadline:
                        ready = eval_js(
                            f"document.readyState === 'complete' && document.querySelectorAll('.native-card').length >= {expected_cards}"
                        )
                        if ready:
                            return
                        time.sleep(0.02)
                    raise RuntimeError(f"Timed out waiting for .native-card on {url}")

                def screenshot(path: Path) -> None:
                    metrics = cdp.call("Page.getLayoutMetrics", on_event=handle_event)
                    content = metrics.get("cssContentSize") or metrics.get("contentSize") or {}
                    w = max(1, int(content.get("width", 390)))
                    h = max(1, int(content.get("height", 860)))
                    res = cdp.call(
                        "Page.captureScreenshot",
                        {
                            "format": "png",
                            "captureBeyondViewport": True,
                            "clip": {"x": 0, "y": 0, "width": w, "height": h, "scale": 1},
                        },
                        on_event=handle_event,
                    )
                    path.write_bytes(base64.b64decode(res["data"]))

                measure_script = """(() => {
                    const card = document.querySelector('.native-card');
                    if (!card) return {ok: false, reason: 'missing .native-card'};
                    const cardRect = card.getBoundingClientRect();
                    const bodyEl = card.querySelector('.card-body');
                    const bodyRect = bodyEl ? bodyEl.getBoundingClientRect() : cardRect;
                    const preWidth = document.documentElement.scrollWidth;
                    const enabledControls = card.querySelectorAll('button:not([disabled]), select:not([disabled])').length;
                    const walker = document.createTreeWalker(card, NodeFilter.SHOW_TEXT);
                    let simCount = 0;
                    while (walker.nextNode()) {
                        if (walker.currentNode.textContent.trim() === '模拟行情') simCount++;
                    }
                    if (!simCount && card.textContent.includes('模拟行情')) simCount = 1;
                    const collapsedCardHeight = Math.round(cardRect.height);
                    const collapsedBodyHeight = Math.round(bodyRect.height);
                    const cardContentWidth = Math.round(bodyRect.width);
                    const firstDetails = card.querySelector('details');
                    const firstDetailsY = firstDetails ? Math.round(firstDetails.getBoundingClientRect().top - cardRect.top) : null;
                    const controls = [...card.querySelectorAll('button, select')].filter(el => !el.closest('details') && el.getClientRects().length);
                    const firstActionY = controls.length ? Math.round(controls[0].getBoundingClientRect().top - cardRect.top) : null;
                    const lastActionBottomY = controls.length ? Math.round(Math.max(...controls.map(el => el.getBoundingClientRect().bottom)) - cardRect.top) : null;
                    const aboveFoldKpis = [...card.querySelectorAll('.col')].filter(el => !el.closest('details') && el.getClientRects().length);
                    const kpisBottomY = aboveFoldKpis.length ? Math.round(Math.max(...aboveFoldKpis.map(el => el.getBoundingClientRect().bottom)) - cardRect.top) : null;
                    const midNumberWraps = [];
                    const rangeRe = /\\d{1,3}(?:,\\d{3})+(?:\\.\\d+)?[–-]\\d{1,3}(?:,\\d{3})+(?:\\.\\d+)?/g;
                    const textWalker = document.createTreeWalker(card, NodeFilter.SHOW_TEXT);
                    while (textWalker.nextNode()) {
                        const node = textWalker.currentNode;
                        if (node.parentElement && node.parentElement.closest('details:not([open])')) continue;
                        let m;
                        while ((m = rangeRe.exec(node.textContent)) !== null) {
                            const r = document.createRange();
                            r.setStart(node, m.index);
                            r.setEnd(node, m.index + m[0].length);
                            const rects = r.getClientRects();
                            if (rects.length > 1) {
                                midNumberWraps.push({text: m[0], lines: rects.length});
                            }
                        }
                    }
                    return {
                        ok: true, preWidth, enabledControls, simCount,
                        collapsedCardHeight, collapsedBodyHeight, cardContentWidth,
                        firstDetailsY, firstActionY, lastActionBottomY, kpisBottomY, midNumberWraps,
                    };
                })()"""

                expand_script = """(() => {
                    const card = document.querySelector('.native-card');
                    for (const summary of card.querySelectorAll('details > summary')) {
                        const rect = summary.getBoundingClientRect();
                        if (rect.width > 0 && rect.height > 0) summary.click();
                    }
                    const postWidth = document.documentElement.scrollWidth;
                    const expandedCardHeight = Math.round(card.getBoundingClientRect().height);
                    const overflow = [...document.querySelectorAll('.markdown,.col,.title-label')]
                        .filter(el => el.getClientRects().length && el.scrollWidth > el.clientWidth + 1)
                        .map(el => el.textContent.slice(0, 80));
                    return {postWidth, expandedCardHeight, overflow};
                })()"""

                for case in cases:
                    for width in WIDTHS:
                        for theme in THEMES:
                            goto_and_wait(f"{gallery_uri}?case={case}&width={width}&theme={theme}", width=width)
                            chk = eval_js(measure_script)
                            assert chk["ok"], (case, width, theme, chk)
                            assert chk["preWidth"] == width, (case, width, theme, "preWidth", chk["preWidth"])
                            assert chk["enabledControls"] == 0, (case, width, theme, "enabledControls", chk["enabledControls"])
                            assert chk["simCount"] >= 1, (case, width, theme, "missing 模拟行情")
                            if capture_shots and width == 390 and case in SHOT_CASES:
                                screenshot(evidence_dir / f"{case}-{width}-{theme}.png")
                            exp = eval_js(expand_script)
                            assert exp["postWidth"] == width, (case, width, theme, "postWidth", exp["postWidth"])
                            assert not exp["overflow"], (case, width, theme, "overflow", exp["overflow"])
                            rows.append({
                                "case": case, "width": width, "theme": theme,
                                "card_content_width": chk["cardContentWidth"],
                                "collapsed_card_height": chk["collapsedCardHeight"],
                                "collapsed_body_height": chk["collapsedBodyHeight"],
                                "expanded_card_height": exp["expandedCardHeight"],
                                "first_details_y": chk["firstDetailsY"],
                                "first_action_y": chk["firstActionY"],
                                "last_action_bottom_y": chk["lastActionBottomY"],
                                "kpis_bottom_y": chk["kpisBottomY"],
                                "mid_number_wraps": chk["midNumberWraps"],
                                "expanded_checked": True,
                            })

                for theme in THEMES:
                    goto_and_wait(f"{gallery_uri}?width=390&theme={theme}", width=875, expected_cards=2)
                    count = eval_js("document.querySelectorAll('.sample .native-card').length")
                    assert count == 2, (theme, count)
                    if capture_shots:
                        screenshot(evidence_dir / f"queued-to-updated-390-{theme}.png")
            finally:
                cdp.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    return rows, failures


def _run_playwright(evidence_dir: Path, chrome: Path, cases: list[str], *, capture_shots: bool) -> tuple[list[dict], list[str]]:
    from playwright.sync_api import sync_playwright

    rows: list[dict] = []
    failures: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=chrome, args=list(CHROME_ARGS))
        context = browser.new_context(service_workers="block")

        def local_only(route):
            if route.request.url.startswith("file:"):
                route.continue_()
            else:
                failures.append(f"non-local request blocked: {route.request.url}")
                route.abort()

        context.route("**/*", local_only)
        page = context.new_page()
        page.on("pageerror", lambda error: failures.append(str(error)))
        for case in cases:
            for width in WIDTHS:
                for theme in THEMES:
                    page.set_viewport_size({"width": width, "height": 860})
                    page.goto((evidence_dir / "gallery.html").resolve().as_uri() + f"?case={case}&width={width}&theme={theme}")
                    page.locator(".native-card").wait_for()
                    assert page.evaluate("document.documentElement.scrollWidth") == width, (case, width, theme)
                    assert not page.locator(".native-card button:enabled, .native-card select:enabled").count()
                    assert page.locator(".native-card").get_by_text("模拟行情", exact=True).count()
                    for detail in page.locator(".native-card details > summary").all():
                        if detail.is_visible():
                            detail.click()
                    assert page.evaluate("document.documentElement.scrollWidth") == width, (case, width, theme)
                    overflow = page.evaluate("""() => [...document.querySelectorAll('.markdown,.col,.title-label')]
                      .filter(el => el.getClientRects().length && el.scrollWidth > el.clientWidth + 1)
                      .map(el => el.textContent.slice(0,80))""")
                    assert not overflow, (case, width, theme, overflow)
                    if capture_shots and width == 390 and case in SHOT_CASES:
                        page.screenshot(path=evidence_dir / f"{case}-{width}-{theme}.png", full_page=True)
                    rows.append({"case": case, "width": width, "theme": theme, "expanded_checked": True})
        for theme in THEMES:
            page.set_viewport_size({"width": 875, "height": 860})
            page.goto((evidence_dir / "gallery.html").resolve().as_uri() + f"?width=390&theme={theme}")
            assert page.locator(".sample .native-card").count() == 2
            if capture_shots:
                page.screenshot(path=evidence_dir / f"queued-to-updated-390-{theme}.png", full_page=True)
        browser.close()
    return rows, failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify offline V6 Feishu card gallery across mobile viewports.")
    parser.add_argument("--evidence-dir", type=Path, required=True, help="Directory with gallery.html and SIMULATED_NON_SENDABLE.json")
    parser.add_argument("--engine", choices=("auto", "cdp", "playwright"), default="auto")
    parser.add_argument("--chrome", type=str, default=None, help="Optional explicit path to local Chromium binary")
    parser.add_argument("--no-screenshots", action="store_true")
    parser.add_argument("--preflight-only", action="store_true")
    args = parser.parse_args(argv)

    info = preflight(engine=args.engine, chrome_path=args.chrome)
    report_path = args.evidence_dir / "BROWSER_QA_REPORT.json"
    if info["status"] != "READY":
        report = info | {"layouts_checked": 0, "cases_checked": 0, "failures": []}
        args.evidence_dir.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, indent=2) + "\n")
        print(f"BROWSER_QA_BLOCKED: {'; '.join(info['missing'])}")
        return 2

    if args.preflight_only:
        print(json.dumps(info, indent=2))
        return 0

    sim_path = args.evidence_dir / "SIMULATED_NON_SENDABLE.json"
    gallery_path = args.evidence_dir / "gallery.html"
    if not sim_path.is_file() or not gallery_path.is_file():
        report = info | {
            "status": "BLOCKED",
            "missing": [str(p) for p in (sim_path, gallery_path) if not p.is_file()],
            "layouts_checked": 0,
            "cases_checked": 0,
            "failures": [],
        }
        report_path.write_text(json.dumps(report, indent=2) + "\n")
        print(f"BROWSER_QA_BLOCKED: missing gallery inputs in {args.evidence_dir}")
        return 2

    cases = list(json.loads(sim_path.read_text())["cards"].keys())
    chrome = Path(info["chromium_path"])
    if info["selected_engine"] == "playwright":
        rows, failures = _run_playwright(args.evidence_dir, chrome, cases, capture_shots=not args.no_screenshots)
    else:
        rows, failures = _run_cdp(args.evidence_dir, chrome, cases, capture_shots=not args.no_screenshots)

    assert not failures, failures
    (args.evidence_dir / "BROWSER_METRICS.json").write_text(json.dumps(rows, indent=2) + "\n")
    report = info | {
        "status": "PASSED",
        "cases_checked": len(cases),
        "layouts_checked": len(rows),
        "widths": list(WIDTHS),
        "themes": list(THEMES),
        "failures": failures,
    }
    report_path.write_text(json.dumps(report, indent=2) + "\n")
    print(f"BROWSER_QA_PASSED ({info['selected_engine']}): {len(rows)} light/dark viewport layouts passed across {len(cases)} cases")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
