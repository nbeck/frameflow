"""GET /health: a real write probe, cached, with nothing in the body but the status (#197)."""

import logging
import sqlite3
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from frameflow.api.app import app
from frameflow.api.dependencies import get_database_connection, get_health_probe
from frameflow.domain import DisplayEvent, Library
from frameflow.history import RotationHistoryRepository
from frameflow.services import health_probe
from frameflow.services.health_probe import (
    CACHE_SECONDS,
    FAILING_SECONDS,
    RECENT_FAILURE_SECONDS,
    HealthProbe,
)
from frameflow.storage import (
    DEFAULT_LIBRARY_ID,
    LibraryExistsError,
    LibraryRepository,
    ServerConnection,
    initialize_database,
    open_existing,
    rollback_if_open,
    write_probe_error,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def database_path(tmp_path: Path) -> Path:
    path = tmp_path / "frameflow.db"
    initialize_database(path).close()
    return path


@pytest.fixture
def lock_holder(database_path: Path) -> Iterator[sqlite3.Connection]:
    """A connection stuck in a write transaction."""

    connection = sqlite3.connect(database_path)
    connection.execute("BEGIN IMMEDIATE")
    yield connection
    connection.close()


@pytest.fixture
def client(database_path: Path) -> Iterator[TestClient]:
    probe = HealthProbe(database_path, lambda: 0.0)
    app.dependency_overrides[get_health_probe] = lambda: probe
    yield TestClient(app)
    del app.dependency_overrides[get_health_probe]


def test_health_is_ok_when_the_database_takes_writes(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.usefixtures("lock_holder")
def test_health_is_503_without_detail_while_the_database_is_locked(client: TestClient) -> None:
    started = time.monotonic()
    response = client.get("/health")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}
    assert time.monotonic() - started < 3  # under the Docker healthcheck's 5 s timeout


def test_health_does_not_touch_the_shared_connection(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail() -> sqlite3.Connection:
        raise AssertionError("/health used the shared connection")

    monkeypatch.setattr("frameflow.api.dependencies.get_database_connection", fail)

    assert client.get("/health").status_code == 200


def test_probe_reports_a_missing_database_and_does_not_create_it(tmp_path: Path) -> None:
    missing = tmp_path / "missing.db"

    assert write_probe_error(missing) == "SQLITE_CANTOPEN"
    assert not missing.exists()


def test_probe_leaves_no_lock_behind(database_path: Path) -> None:
    assert write_probe_error(database_path) is None

    connection = sqlite3.connect(database_path, timeout=0)
    try:
        connection.execute("BEGIN IMMEDIATE")
    finally:
        connection.close()


def test_the_probe_is_cached_and_logs_only_changes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    now = 100.0
    error: str | None = None
    probes: list[Path] = []

    def fake(path: Path) -> str | None:
        probes.append(path)
        return error

    monkeypatch.setattr(health_probe, "write_probe_error", fake)
    caplog.set_level(logging.INFO, logger="frameflow.services.health")
    probe = HealthProbe(Path("/private/frameflow.db"), lambda: 0.0, clock=lambda: now)

    assert probe.writable()
    error = "SQLITE_BUSY"
    now += CACHE_SECONDS - 0.1
    assert probe.writable()  # still the cached answer
    assert len(probes) == 1

    for _ in range(2):
        now += CACHE_SECONDS
        assert not probe.writable()
    error = None
    now += CACHE_SECONDS
    assert probe.writable()

    assert len(probes) == 4
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("WARNING", "Health: the database cannot save changes (SQLITE_BUSY)"),
        ("INFO", "Health: the database can save changes again"),
    ]


# --- The server's shared connection stuck alone (#197) ----------------------------------


class Server:
    """The app's real shared connection and health check, on a clock the test moves."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = 1000.0
        self.connection: ServerConnection = get_database_connection()
        monkeypatch.setattr(self.connection, "clock", lambda: self.now)
        monkeypatch.setattr(get_health_probe(), "_clock", lambda: self.now)
        self.client = TestClient(app)

    def write(self, connection: sqlite3.Connection | None = None) -> None:
        LibraryRepository(connection or self.connection).set_status(DEFAULT_LIBRARY_ID, "ok")

    def fail_write(self, connection: sqlite3.Connection | None = None) -> None:
        """A write that fails on this connection only: its snapshot is older than a commit."""

        connection = connection or self.connection
        connection.execute("BEGIN")
        connection.execute("SELECT * FROM libraries").fetchall()
        other = sqlite3.connect(get_health_probe()._path)
        other.execute("UPDATE libraries SET name = name || '.'")
        other.commit()
        other.close()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            self.write(connection)

    def health(self) -> tuple[int, object]:
        self.now += CACHE_SECONDS  # past the cached answer
        response = self.client.get("/health")
        return response.status_code, response.json()


_OK = (200, {"status": "ok"})
_UNAVAILABLE = (503, {"status": "unavailable"})


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Server:
    return Server(monkeypatch)


def test_health_is_503_once_every_shared_write_failed_for_a_minute(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="frameflow.services.health")
    server.fail_write()
    started = server.now
    server.now = started + FAILING_SECONDS - 1
    server.fail_write()
    assert server.health() == _OK

    server.now = started + FAILING_SECONDS + 10
    server.fail_write()
    assert write_probe_error(get_health_probe()._path) is None  # a fresh connection still writes
    assert server.health() == _UNAVAILABLE
    assert server.health() == _UNAVAILABLE

    server.write()
    assert server.health() == _OK
    assert [r.getMessage() for r in caplog.records if r.name == "frameflow.services.health"] == [
        "Health: the database cannot save changes"
        " (every write on the server's connection failed for 70s)",
        "Health: the database can save changes again",
    ]


def test_one_success_restarts_the_minute(server: Server) -> None:
    server.fail_write()
    server.now += FAILING_SECONDS - 1
    server.write()
    server.now += 1
    server.fail_write()
    server.now += FAILING_SECONDS - 1
    server.fail_write()

    assert server.health() == _OK


def test_an_isolated_failure_never_makes_health_503(server: Server) -> None:
    server.fail_write()
    server.now += 100 * FAILING_SECONDS

    assert server.health() == _OK


def test_two_stray_failures_do_not_keep_health_503(server: Server) -> None:
    """A quiet night: no write succeeds between or after them, because none is tried."""

    server.fail_write()
    server.now += FAILING_SECONDS + 1
    server.fail_write()
    failed_at = server.now
    assert server.health() == _UNAVAILABLE

    server.now = failed_at + RECENT_FAILURE_SECONDS - CACHE_SECONDS
    assert server.health() == _UNAVAILABLE  # exactly 300 s after the latest failure
    assert server.health() == _OK


def test_the_workers_connection_does_not_count(server: Server) -> None:
    worker = open_existing(get_health_probe()._path)
    try:
        for _ in range(3):
            server.fail_write(worker)
            server.now += FAILING_SECONDS
        assert server.health() == _OK

        # Nor does its success clear the server's failures.
        server.fail_write()
        server.now += FAILING_SECONDS
        server.fail_write()
        server.write(worker)
        assert server.health() == _UNAVAILABLE
    finally:
        worker.close()


def test_only_a_real_write_or_a_database_failure_is_recorded(server: Server) -> None:
    libraries = LibraryRepository(server.connection)
    duplicate = Library(id=DEFAULT_LIBRARY_ID, name="again", provider="local")
    server.fail_write()
    server.now += FAILING_SECONDS
    server.fail_write()

    # Neither a refused duplicate nor a removal that finds nothing saved anything.
    with pytest.raises(LibraryExistsError):
        libraries.add(duplicate)
    assert libraries.remove_with_data("nobody") is None
    assert server.connection.write_failure_seconds(RECENT_FAILURE_SECONDS) == FAILING_SECONDS

    server.write()
    with pytest.raises(LibraryExistsError):
        libraries.add(duplicate)
    server.now += FAILING_SECONDS
    with pytest.raises(LibraryExistsError):
        libraries.add(duplicate)
    assert server.connection.write_failure_seconds(RECENT_FAILURE_SECONDS) == 0


def test_rotation_history_writes_are_counted(server: Server) -> None:
    """The write behind every served photo, not just the one these tests use."""

    history = RotationHistoryRepository(server.connection)
    event = DisplayEvent("no-photo", "kitchen", datetime(2026, 12, 31, tzinfo=UTC))
    blocker = sqlite3.connect(get_health_probe()._path)
    server.connection.execute("PRAGMA busy_timeout=0")
    blocker.execute("BEGIN IMMEDIATE")
    for _ in range(2):
        with pytest.raises(sqlite3.OperationalError):
            history.record(DEFAULT_LIBRARY_ID, event)
        server.now += FAILING_SECONDS
    blocker.close()
    rollback_if_open(server.connection)

    assert server.connection.write_failure_seconds(RECENT_FAILURE_SECONDS) == FAILING_SECONDS


def test_health_never_opens_the_shared_connection(tmp_path: Path) -> None:
    initialize_database(tmp_path / "default.db").close()

    assert TestClient(app).get("/health").status_code == 200
    assert not get_database_connection.cache_info().currsize
