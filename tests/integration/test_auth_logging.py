"""Tokens never reach uvicorn's real access log (ADR-0011)."""

import logging
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator

import pytest
import uvicorn

from frameflow.api.app import app
from frameflow.api.dependencies import AuthConfig, get_auth_config

pytestmark = pytest.mark.integration

ADMIN = "admin-" + "a" * 40
KITCHEN = "kitchen-" + "k" * 40


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def server_url() -> Iterator[str]:
    """Run the real app under uvicorn with uvicorn's default logging configuration."""

    app.dependency_overrides[get_auth_config] = lambda: AuthConfig(
        disabled=False, admin_token=ADMIN, display_tokens={"kitchen": KITCHEN}
    )
    port = _free_port()
    # lifespan off: startup validation is covered elsewhere; this test is about logging.
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off", access_log=True)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        app.dependency_overrides.clear()


def _status(url: str, headers: dict[str, str] | None = None) -> int:
    try:
        request = urllib.request.Request(url, headers=headers or {})  # noqa: S310 (localhost)
        with urllib.request.urlopen(request) as r:  # noqa: S310
            return int(r.status)
    except urllib.error.HTTPError as exc:
        return exc.code


@pytest.mark.usefixtures("default_database")
def test_tokens_never_reach_access_or_application_logs(server_url: str) -> None:
    access = _Capture()
    everything = _Capture()
    # uvicorn's default config sets propagate=False on uvicorn.access, so attach directly.
    logging.getLogger("uvicorn.access").addHandler(access)
    logging.getLogger().addHandler(everything)
    try:
        assert _status(f"{server_url}/displays/kitchen/photo.jpg?token={KITCHEN}&f=.jpg") != 401
        assert _status(f"{server_url}/displays/kitchen/photo.jpg?token={ADMIN}") == 401
        assert _status(f"{server_url}/status?token={ADMIN}") == 401
        assert _status(f"{server_url}/health", {"Authorization": f"Bearer {ADMIN}"}) == 200
    finally:
        logging.getLogger("uvicorn.access").removeHandler(access)
        logging.getLogger().removeHandler(everything)

    assert any("token=REDACTED" in message for message in access.messages), access.messages
    for message in access.messages + everything.messages:
        assert KITCHEN not in message
        assert ADMIN not in message
