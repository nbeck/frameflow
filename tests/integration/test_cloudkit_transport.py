"""UrllibTransport against a local HTTP server on 127.0.0.1 (RM3a, issue #141).

No request leaves the machine: the server is local and every redirect it sends points
at a host outside the allowlist, which the transport must refuse before connecting.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from frameflow.providers.cloudkit import (
    HttpRequest,
    TransportError,
    UrllibTransport,
    host_allowed,
)

pytestmark = pytest.mark.integration


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass  # keep test output quiet

    def _send(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        sent = self.rfile.read(length)
        if self.path == "/ok":
            self._send(200, b'{"echo": ' + sent + b"}", {"X-Synth": "yes"})
        elif self.path == "/error":
            self._send(503, b'{"serverErrorCode": "TRY_AGAIN_LATER"}', {"Retry-After": "30"})
        elif self.path == "/slow":
            time.sleep(1.0)
            self._send(200, b"{}")
        elif self.path == "/big":
            self._send(200, b"x" * 2048)
        elif self.path == "/big-error":
            self._send(500, b"x" * 2048)
        elif self.path == "/redirect":
            self._send(302, b"", {"Location": "https://evil.example.com/steal"})
        else:
            self._send(404, b"")


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    for name in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    except OSError as exc:  # pragma: no cover - depends on the sandbox
        pytest.skip(f"cannot bind 127.0.0.1 here: {exc}")
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def post(base: str, path: str, *, timeout: float = 5.0, max_bytes: int = 1024) -> HttpRequest:
    return HttpRequest(
        method="POST",
        url=base + path,
        headers={"content-type": "text/plain"},
        body=b'"synthetic"',
        timeout=timeout,
        max_bytes=max_bytes,
    )


def test_success_returns_status_lower_case_headers_and_body(server: str) -> None:
    response = UrllibTransport()(post(server, "/ok"))

    assert response.status == 200
    assert response.headers["x-synth"] == "yes"
    assert response.body == b'{"echo": "synthetic"}'


def test_http_error_status_comes_back_as_a_response(server: str) -> None:
    response = UrllibTransport()(post(server, "/error"))

    assert response.status == 503
    assert response.headers["retry-after"] == "30"
    assert b"TRY_AGAIN_LATER" in response.body


def test_timeout_is_a_transport_error_without_context(server: str) -> None:
    with pytest.raises(TransportError) as caught:
        UrllibTransport()(post(server, "/slow", timeout=0.2))

    assert str(caught.value) == "timeout"
    assert caught.value.__context__ is None
    assert server not in str(caught.value)


@pytest.mark.parametrize("path", ["/big", "/big-error"])
def test_response_over_the_cap_is_refused(server: str, path: str) -> None:
    with pytest.raises(TransportError, match="response too large"):
        UrllibTransport()(post(server, path))


def test_redirect_to_a_host_outside_the_allowlist_is_refused(server: str) -> None:
    with pytest.raises(TransportError, match="redirect refused") as caught:
        UrllibTransport()(post(server, "/redirect"))

    assert "evil.example.com" not in str(caught.value)


def test_connection_refused_is_a_network_error() -> None:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]  # closed again before the request

    with pytest.raises(TransportError, match="network error"):
        UrllibTransport()(post(f"http://127.0.0.1:{port}", "/ok", timeout=2.0))


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://p01-ckdatabasews.icloud.com/x", True),
        ("https://p01-ckdatabasews.icloud.com:443/x", True),
        ("http://p01-ckdatabasews.icloud.com/x", False),
        ("https://p01-ckdatabasews.icloud.com:8443/x", False),
        ("https://icloud.com.evil.example/x", False),
        ("https://evilicloud.com/x", False),
        ("https://[bad/x", False),
    ],
)
def test_host_allowed(url: str, allowed: bool) -> None:
    assert host_allowed(url, (".icloud.com",)) is allowed
