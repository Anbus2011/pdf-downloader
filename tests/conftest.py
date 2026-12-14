"""Shared fixtures: a local mock HTTP server and an isolated save area.

No test touches the internet. The mock server listens on 127.0.0.1, which the
SSRF guard refuses by design, so the `allow_loopback` fixture relaxes the guard
for that one address only.
"""

from __future__ import annotations

import asyncio
import io
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from pypdf import PdfWriter

import server


def make_pdf(pages: int = 2) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


PDF_BYTES = make_pdf(2)
OTHER_PDF_BYTES = make_pdf(3)
HTML_BYTES = (
    b"<!DOCTYPE html><html><head><title>Just a moment...</title></head>"
    b"<body><p>Checking your browser before accessing the site.</p></body></html>"
)


class MockHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # no Content-Length needed: the body ends at close

    def log_message(self, *args):  # keep test output quiet
        pass

    def _send(self, status, body=b"", headers=None, content_length=True):
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        if content_length:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        self.server.requests.append((parts.path, dict(self.headers.items())))
        self.server.targets.append(self.path)  # path and query exactly as sent
        pdf = {"Content-Type": "application/pdf"}
        path = unquote(parts.path)

        if path == "/status":
            # Any status code, optionally with a Retry-After header.
            headers = {"Content-Type": "text/html"}
            if "retry" in query:
                headers["Retry-After"] = query["retry"][0]
            self._send(int(query["code"][0]), b"<html><title>Slow Down</title></html>", headers)
        elif path == "/slow.pdf":
            # Takes a moment and records how many requests were in flight at once.
            with self.server.guard:
                self.server.inflight += 1
                self.server.max_inflight = max(self.server.max_inflight, self.server.inflight)
            time.sleep(0.1)
            with self.server.guard:
                self.server.inflight -= 1
            self._send(200, PDF_BYTES, pdf)
        elif path == "/together.pdf":
            # Answers only once two requests are in flight at the same time.
            try:
                self.server.barrier.wait(timeout=5)
            except threading.BrokenBarrierError:
                self._send(500, b"never saw two requests at once")
            else:
                self._send(200, PDF_BYTES, pdf)
        # Rewritten (direct) form refused with 403, "?file=" form works.
        elif path.startswith("/cd/system/files/"):
            self._send(403, b"<html><title>Access Denied</title></html>", {"Content-Type": "text/html"})
        elif path == "/cd/system/files":
            self._send(200, OTHER_PDF_BYTES, pdf)
        # Both forms refused with 403.
        elif path.startswith("/dd/system/files"):
            self._send(403, b"<html><title>Access Denied</title></html>", {"Content-Type": "text/html"})
        elif path in ("/ok.pdf", "/files/LM317 rev B.pdf", "/download"):
            self._send(200, PDF_BYTES, pdf)
        elif path == "/other.pdf":
            self._send(200, OTHER_PDF_BYTES, pdf)
        elif path == "/attachment":
            self._send(200, PDF_BYTES, {**pdf, "Content-Disposition": 'attachment; filename="TPS54331 datasheet.pdf"'})
        elif path == "/attachment-evil":
            self._send(200, PDF_BYTES, {**pdf, "Content-Disposition": 'attachment; filename="..\\..\\evil.exe"'})
        elif path == "/":
            self._send(200, PDF_BYTES, pdf)
        # A site shaped like TDK's: the "?file=" form is refused, the direct path works.
        elif path == "/en/system/files":
            self._send(403, b"<html><title>Access Denied</title></html>", {"Content-Type": "text/html"})
        elif path == "/en/system/files/dam/doc/ok file.pdf":
            self._send(200, PDF_BYTES, pdf)
        # The opposite: only the "?file=" form works, the direct path is a 404.
        elif path == "/fb/system/files":
            self._send(200, OTHER_PDF_BYTES, pdf)
        # A wrapper link as TI serves it to a plain client: HTTP 200, HTML, nothing in it.
        elif path == "/wrapper":
            self._send(200, b"", {"Content-Type": "text/html;charset=utf-8"})
        # An empty page whose only pointer to the PDF is a Refresh header.
        elif path == "/refresh":
            self._send(200, b"", {"Content-Type": "text/html", "Refresh": "0; url=/ok.pdf"})
        elif path == "/html":
            self._send(200, HTML_BYTES, {"Content-Type": "text/html; charset=utf-8"})
        elif path == "/html-as-pdf":
            self._send(200, HTML_BYTES, pdf)
        elif path == "/plain":
            self._send(200, b"Access denied.\nPlease sign in to continue.", {"Content-Type": "text/plain"})
        elif path == "/empty":
            self._send(200, b"", pdf)
        elif path == "/forbidden":
            self._send(403, b"<html><title>Access Denied</title></html>", {"Content-Type": "text/html"})
        elif path == "/redirect":
            self._send(302, headers={"Location": "/hop2"})
        elif path == "/hop2":
            self._send(301, headers={"Location": "/ok.pdf#page=2"})
        elif path == "/redirect-to":
            self._send(302, headers={"Location": query["to"][0]})
        elif path == "/loop":
            self._send(302, headers={"Location": "/loop"})
        elif path == "/big-stream":
            # No Content-Length: the size is only discovered while streaming.
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.end_headers()
            block = b"%PDF-1.7\n" + b"0" * (256 * 1024)
            try:
                for _ in range(16):  # about 4 MB
                    self.wfile.write(block)
            except OSError:
                pass  # client hung up once the cap tripped
        elif path == "/big-declared":
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(500 * 1024 * 1024))
            self.end_headers()
            self.wfile.write(b"%PDF-1.7\n")
        else:
            self._send(404, b"<html><title>Not Found</title></html>", {"Content-Type": "text/html"})


class MockServer:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        self.httpd.daemon_threads = True
        self.httpd.requests = []
        self.httpd.targets = []
        self.httpd.guard = threading.Lock()
        self.httpd.inflight = 0
        self.httpd.max_inflight = 0
        self.httpd.barrier = threading.Barrier(2)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    @property
    def requests(self):
        return self.httpd.requests

    @property
    def targets(self):
        return self.httpd.targets

    def url(self, path: str) -> str:
        return self.base + path

    def at(self, host: str, path: str) -> str:
        """The same server under another host name (needs the fake_dns fixture)."""
        return f"http://{host}:{self.httpd.server_address[1]}{path}"


@pytest.fixture()
def mock():
    srv = MockServer()
    srv.thread.start()
    yield srv
    srv.httpd.shutdown()
    srv.httpd.server_close()


@pytest.fixture()
def allow_loopback(monkeypatch):
    """Let the mock server's address through the SSRF guard; nothing else changes."""
    real = server._is_blocked_ip
    monkeypatch.setattr(server, "_is_blocked_ip", lambda ip: ip != "127.0.0.1" and real(ip))


class FakeClock:
    """Stands in for the wall clock and for sleeping: a sleep just moves the clock."""

    def __init__(self):
        self.t = 1_800_000_000.0
        self.sleeps = []

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds
        await asyncio.sleep(0)

    def advance(self, seconds: float) -> None:
        self.t += seconds


RATE_ENV = ("PDF_HOST_INTERVAL_S", "PDF_MAX_PER_MIN", "PDF_MAX_PER_HOUR", "PDF_COOLDOWN_MIN")


@pytest.fixture(autouse=True)
def clock(monkeypatch, tmp_path):
    """Every test gets a fake clock, a fresh rate limiter and its own state.json."""
    fake = FakeClock()
    monkeypatch.setattr(server, "_now", fake.now)
    monkeypatch.setattr(server, "_sleep", fake.sleep)
    monkeypatch.setattr(server, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(server, "_limiter", None)
    for name in RATE_ENV:
        monkeypatch.delenv(name, raising=False)
    return fake


@pytest.fixture()
def restart(monkeypatch):
    """Simulate a server restart: the next call builds a new limiter from state.json."""
    return lambda: monkeypatch.setattr(server, "_limiter", None)


@pytest.fixture()
def fake_dns(monkeypatch):
    """Make every "*.test" host name resolve to the mock server."""
    real = server._resolve_public

    async def resolve(host, port):
        if host.endswith(".test"):
            return ["127.0.0.1"]
        return await real(host, port)

    monkeypatch.setattr(server, "_resolve_public", resolve)


@pytest.fixture()
def mock_rule(monkeypatch):
    """Apply the TDK rewrite to the mock server's host as well."""
    rule = server.RewriteRule(site="mock", host="127.0.0.1", rewrite=server._file_query_to_path)
    monkeypatch.setattr(server, "URL_REWRITES", [*server.URL_REWRITES, rule])


@pytest.fixture()
def area(tmp_path, monkeypatch):
    """An allowed root with a default folder, plus a folder that is NOT allowed."""

    class Area:
        allowed = tmp_path / "allowed"
        second = tmp_path / "second"
        default = tmp_path / "allowed" / "datasheets"
        outside = tmp_path / "outside"

    for folder in (Area.allowed, Area.second, Area.default, Area.outside):
        folder.mkdir(parents=True)
    monkeypatch.setenv("PDF_ALLOWED_DIRS", f"{Area.allowed};{Area.second}")
    monkeypatch.setenv("PDF_DEFAULT_DIR", str(Area.default))
    monkeypatch.delenv("PDF_MAX_MB", raising=False)
    monkeypatch.delenv("PDF_TIMEOUT_S", raising=False)
    return Area


def run(coro):
    return asyncio.run(coro)


def all_files(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())
