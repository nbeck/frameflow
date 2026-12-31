# SPDX-License-Identifier: Apache-2.0
"""Shared pytest configuration for FrameFlow tests."""

import hashlib
import io
import json
import socket
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from PIL import Image

from frameflow.api.app import app
from frameflow.api.dependencies import (
    get_access_key_set,
    get_admin_page_settings,
    get_auth_config,
    get_database_connection,
    get_display_repository,
    get_health_probe,
    get_history_repository,
    get_library_repository,
    get_settings,
)
from frameflow.config.defaults import DEFAULT_DATABASE_PATH
from frameflow.domain import DisplayEvent, Library, LocalSource, Photo
from frameflow.history import RotationHistoryRepository
from frameflow.metadata import register_image_formats
from frameflow.providers.cloudkit import HttpRequest, HttpResponse, UrllibTransport
from frameflow.security.access_jwt import AccessKeySet
from frameflow.storage import (
    DEFAULT_LIBRARY_ID,
    DisplayRepository,
    LibraryRepository,
    PhotoRepository,
    initialize_database,
)

HeicFactory = Callable[[Path, tuple[int, int]], Path]

CLOUDKIT_FIXTURES = Path(__file__).parent / "fixtures" / "cloudkit"
SHAREDSTREAMS_FIXTURES = Path(__file__).parent / "fixtures" / "sharedstreams"


_DEV_DATABASE_STATE = pytest.StashKey[int | None]()


def _dev_database(session: pytest.Session) -> Path:
    return session.config.rootpath / DEFAULT_DATABASE_PATH


def _mtime_ns(path: Path) -> int | None:
    return path.stat().st_mtime_ns if path.exists() else None


def pytest_sessionstart(session: pytest.Session) -> None:
    """Remember whether the default database existed before any test ran (#166)."""

    session.config.stash[_DEV_DATABASE_STATE] = _mtime_ns(_dev_database(session))


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Fail the run if tests created the default database; warn if they may have changed it.

    _isolated_database_path keeps tests off it. A database that already existed can also be
    written by a dev server or the CLI during the run, so a change to it only warns.
    """

    path = _dev_database(session)
    before = session.config.stash.get(_DEV_DATABASE_STATE, None)
    after = _mtime_ns(path)
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if before is None and after is not None:
        message = f"FAILED: the test run created {path}; tests must use tmp_path databases"
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    elif before is not None and after != before:
        message = f"WARNING: {path} changed during the test run (a test or another process)"
    else:
        return
    if reporter is not None:
        reporter.write_line(message, red=True, bold=True)
    else:
        print(message)


def _close_cached_connection() -> None:
    if get_database_connection.cache_info().currsize:
        get_database_connection().close()
    get_database_connection.cache_clear()


@pytest.fixture(autouse=True)
def _isolated_database_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Point the default database at tmp_path, never data/frameflow.db (#166, #124).

    Settings built in tests read the environment too, so this also covers code that opens
    settings.database_path itself. Tests that need a specific path still pass their own.
    """

    monkeypatch.setenv("FRAMEFLOW_DATABASE_PATH", str(tmp_path / "default.db"))
    get_settings.cache_clear()
    get_health_probe.cache_clear()
    _close_cached_connection()
    yield
    _close_cached_connection()
    get_health_probe.cache_clear()
    get_settings.cache_clear()


@pytest.fixture
def default_database() -> sqlite3.Connection:
    """Create the default database, as startup does. /health is 503 without it (#197)."""

    return get_database_connection()


@pytest.fixture(autouse=True)
def _auth_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run tests with FRAMEFLOW_AUTH_DISABLED=true unless they configure tokens.

    Authentication is on by default (ADR-0011). Tests of auth itself override
    get_auth_config or clear this variable.
    """

    for name in ("FRAMEFLOW_ADMIN_TOKEN", "FRAMEFLOW_DISPLAY_TOKENS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FRAMEFLOW_AUTH_DISABLED", "true")
    # The admin page (ADR-0015) is off unless a test turns it on. Empty beats any .env value.
    for name in ADMIN_PAGE_ENV:
        monkeypatch.setenv(name, "")
    _clear_setting_caches()
    yield
    _clear_setting_caches()


ADMIN_PAGE_ENV = ("FRAMEFLOW_ACCESS_TEAM_DOMAIN", "FRAMEFLOW_ACCESS_AUD", "FRAMEFLOW_ADMIN_EMAILS")


def _clear_setting_caches() -> None:
    for cached in (get_settings, get_auth_config, get_admin_page_settings, get_access_key_set):
        cached.cache_clear()


@pytest.fixture(autouse=True)
def _isolated_display_repository(tmp_path: Path) -> Iterator[None]:
    """Give display auth an empty per-test displays table, never the default database path.

    The database is created only if a request reaches require_display_token. Tests of the
    displays table override get_display_repository themselves.
    """

    connections: list[sqlite3.Connection] = []

    def repository() -> DisplayRepository:
        if not connections:
            connections.append(initialize_database(tmp_path / "displays-auth.db"))
        return DisplayRepository(connections[0])

    app.dependency_overrides[get_display_repository] = repository
    yield
    if app.dependency_overrides.get(get_display_repository) is repository:
        del app.dependency_overrides[get_display_repository]
    for connection in connections:
        connection.close()


@pytest.fixture(autouse=True)
def _isolated_library_repository(tmp_path: Path) -> Iterator[None]:
    """Give GET /status's libraries section a per-test database, never the default path.

    Tests of the libraries section override get_library_repository themselves.
    """

    connections: list[sqlite3.Connection] = []

    def repository() -> LibraryRepository:
        if not connections:
            connections.append(initialize_database(tmp_path / "libraries-status.db"))
        return LibraryRepository(connections[0])

    app.dependency_overrides[get_library_repository] = repository
    yield
    if app.dependency_overrides.get(get_library_repository) is repository:
        del app.dependency_overrides[get_library_repository]
    for connection in connections:
        connection.close()


def _write_heic(path: Path, size: tuple[int, int]) -> Path:
    """Encode a synthetic (generated, never personal) HEIC image at path."""

    register_image_formats()
    Image.new("RGB", size, color=(30, 120, 200)).save(path, format="HEIF")
    return path


@pytest.fixture
def make_heic() -> HeicFactory:
    """Return a factory that writes a valid synthetic HEIC file."""

    return _write_heic


@pytest.fixture
def make_header_damaged_heic() -> HeicFactory:
    """Return a factory for a HEIC whose metadata boxes are cut off.

    Only the leading `ftyp` box survives, so Pillow cannot identify the file.
    """

    def factory(path: Path, size: tuple[int, int]) -> Path:
        data = _write_heic(path, size).read_bytes()
        ftyp_length = int.from_bytes(data[0:4], "big")
        path.write_bytes(data[:ftyp_length])
        return path

    return factory


@pytest.fixture
def make_data_truncated_heic() -> HeicFactory:
    """Return a factory for a HEIC with intact metadata but cut-off image data.

    The file is cut halfway through the `mdat` box, so its header still reports
    dimensions while the pixel data cannot be decoded.
    """

    def factory(path: Path, size: tuple[int, int]) -> Path:
        data = _write_heic(path, size).read_bytes()
        mdat_offset = data.index(b"mdat")
        path.write_bytes(data[: mdat_offset + (len(data) - mdat_offset) // 2])
        return path

    return factory


# --- CloudKit reference provider (RM3) ------------------------------------------------


def ck_fixture(name: str) -> dict[str, Any]:
    """Load one synthetic CloudKit fixture (tests/fixtures/cloudkit/<name>.json)."""

    data: dict[str, Any] = json.loads((CLOUDKIT_FIXTURES / f"{name}.json").read_text())
    return data


def ck_response(
    name_or_body: str | Mapping[str, Any],
    status: int = 200,
    headers: Mapping[str, str] | None = None,
) -> HttpResponse:
    """An HttpResponse whose body is a fixture (by name) or the given JSON object."""

    body = ck_fixture(name_or_body) if isinstance(name_or_body, str) else name_or_body
    return HttpResponse(status=status, headers=dict(headers or {}), body=json.dumps(body).encode())


def ck_jpeg(
    color: tuple[int, int, int] = (40, 120, 200), size: tuple[int, int] = (16, 12)
) -> bytes:
    """A synthetic solid-colour JPEG, built in memory (the rendition bytes in fetch tests)."""

    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="JPEG")
    return buffer.getvalue()


def ck_image(data: bytes | None = None, status: int = 200) -> HttpResponse:
    """A CDN response carrying JPEG bytes (a fresh synthetic JPEG by default)."""

    body = ck_jpeg() if data is None else data
    return HttpResponse(status=status, headers={"content-type": "image/jpeg"}, body=body)


class FakeTransport:
    """An ordered script of (method, path suffix, response or exception).

    Records every request. An unscripted request fails the test; a scripted response left
    unused fails it at teardown (see the fake_transport fixture).
    """

    def __init__(self) -> None:
        self.script: list[tuple[str, str, HttpResponse | BaseException]] = []
        self.requests: list[HttpRequest] = []

    def add(self, method: str, path_suffix: str, response: HttpResponse | BaseException) -> None:
        self.script.append((method, path_suffix, response))

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        path = urlsplit(request.url).path
        if not self.script:
            pytest.fail(f"unscripted request: {request.method} {path}")
        method, suffix, response = self.script.pop(0)
        assert request.method == method, f"expected {method}, got {request.method}"
        assert path.endswith(suffix), f"expected a path ending {suffix}, got {path}"
        if isinstance(response, BaseException):
            raise response
        return response

    def bodies(self) -> list[dict[str, Any]]:
        """The JSON bodies sent, in order."""

        return [json.loads(r.body or b"null") for r in self.requests]

    def paths(self) -> list[str]:
        return [urlsplit(r.url).path for r in self.requests]


@pytest.fixture
def fake_transport() -> Iterator[FakeTransport]:
    """A FakeTransport that must be used up by the end of the test."""

    transport = FakeTransport()
    yield transport
    unused = [(method, suffix) for method, suffix, _ in transport.script]
    assert not unused, f"scripted responses left unused: {unused}"


def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def blocked(*_args: object, **_kwargs: object) -> Any:
        raise RuntimeError("network blocked in tests")

    monkeypatch.setattr(UrllibTransport, "__call__", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)


@pytest.fixture
def cloudkit_no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make any real network use fail loudly: the default transport and socket connects."""

    _block_network(monkeypatch)


# --- Legacy shared album reference provider (issue #157) --------------------------------


def ss_fixture(name: str) -> dict[str, Any]:
    """Load one synthetic sharedstreams fixture (tests/fixtures/sharedstreams/<name>.json)."""

    data: dict[str, Any] = json.loads((SHAREDSTREAMS_FIXTURES / f"{name}.json").read_text())
    return data


def ss_response(
    name_or_body: str | Mapping[str, Any],
    status: int = 200,
    headers: Mapping[str, str] | None = None,
) -> HttpResponse:
    """An HttpResponse whose body is a fixture (by name) or the given JSON object."""

    body = ss_fixture(name_or_body) if isinstance(name_or_body, str) else name_or_body
    return HttpResponse(status=status, headers=dict(headers or {}), body=json.dumps(body).encode())


@pytest.fixture
def sharedstreams_no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make any real network use fail loudly, as cloudkit_no_network does."""

    _block_network(monkeypatch)


# --- Admin page (ADR-0015) --------------------------------------------------------------

ADMIN_TEAM = "https://example-team.cloudflareaccess.com"
ADMIN_AUD = "aud-tag-" + "0" * 56
ADMIN_EMAIL = "operator@example.com"
ADMIN_KID = "test-kid-1"


class AdminPage:
    """The admin page turned on with synthetic settings and a local RSA signing key.

    Keys come from a fake fetch, never from Cloudflare. fetches counts certs fetches.
    """

    def __init__(self) -> None:
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kids: dict[str, Any] = {ADMIN_KID: self.private_key}
        self.fetches = 0
        self.fail_fetch = False
        self.now = 0.0

    def fetch(self, _url: str) -> bytes:
        self.fetches += 1
        if self.fail_fetch:
            raise TimeoutError("synthetic timeout")
        keys = []
        for kid, private in self.kids.items():
            jwk = RSAAlgorithm.to_jwk(private.public_key(), as_dict=True)
            keys.append({**jwk, "kid": kid, "alg": "RS256", "use": "sig"})
        return json.dumps({"keys": keys}).encode()

    def claims(self, **overrides: Any) -> dict[str, Any]:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": ADMIN_TEAM,
            "aud": [ADMIN_AUD],
            "sub": "subject-1234",
            "email": ADMIN_EMAIL,
            "iat": now,
            "nbf": now,
            "exp": now + 600,
        }
        claims.update(overrides)
        return {key: value for key, value in claims.items() if value is not None}

    def token(self, kid: str = ADMIN_KID, key: Any = None, **overrides: Any) -> str:
        return jwt.encode(
            self.claims(**overrides),
            key if key is not None else self.kids.get(kid, self.private_key),
            algorithm="RS256",
            headers={"kid": kid},
        )

    def headers(self, **overrides: Any) -> dict[str, str]:
        return {"Cf-Access-Jwt-Assertion": self.token(**overrides)}


@pytest.fixture
def admin_page(monkeypatch: pytest.MonkeyPatch) -> Iterator[AdminPage]:
    """Turn /admin on: the three settings, cleared caches and a fake key fetch."""

    page = AdminPage()
    monkeypatch.setenv("FRAMEFLOW_ACCESS_TEAM_DOMAIN", ADMIN_TEAM)
    monkeypatch.setenv("FRAMEFLOW_ACCESS_AUD", ADMIN_AUD)
    monkeypatch.setenv("FRAMEFLOW_ADMIN_EMAILS", f"{ADMIN_EMAIL}, second@example.com")
    _clear_setting_caches()
    keys = AccessKeySet(f"{ADMIN_TEAM}/cdn-cgi/access/certs", fetch=page.fetch)
    app.dependency_overrides[get_access_key_set] = lambda: keys
    yield page
    app.dependency_overrides.pop(get_access_key_set, None)
    _clear_setting_caches()


# Synthetic admin page data (AD1b). The link and digest are fakes the secret scan looks for.
ADMIN_LINK_ENC = "synthetic-link-token-enc-" + "e" * 32
ADMIN_TABLE_TOKEN = "synthetic-hallway-token-" + "h" * 32


class AdminData:
    """One seeded database behind the library, display and history repositories.

    Libraries: default (local) and family (ck, link set). Displays: hallway (table, family).
    History: one default-library photo, served by `kitchen` (an env display, if a test sets
    FRAMEFLOW_DISPLAY_TOKENS) one hour before `now`.
    """

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self.now = datetime.now(UTC)
        self.libraries = LibraryRepository(connection)
        self.displays = DisplayRepository(connection)
        self.history = RotationHistoryRepository(connection)
        self.libraries.add_reference(
            Library(id="family", name="Family", provider="ck", link_token_enc=ADMIN_LINK_ENC),
            limit=5,
        )
        digest = hashlib.sha256(ADMIN_TABLE_TOKEN.encode()).hexdigest()
        self.digest = digest
        self.displays.add("hallway", "family", digest)
        PhotoRepository(connection).upsert(
            Photo(
                id="hash-1",
                library_id=DEFAULT_LIBRARY_ID,
                source=LocalSource(Path("/photos/one.jpg")),
                content_hash="hash-1",
                file_size=100,
                width=1920,
                height=1080,
                image_format="JPEG",
                modified_at=self.now,
            )
        )
        self.served("kitchen", hours_ago=1)

    def served(self, display_id: str, hours_ago: float) -> None:
        self.history.record(
            DEFAULT_LIBRARY_ID,
            DisplayEvent(
                photo_id="hash-1",
                client_id=display_id,
                displayed_at=self.now - timedelta(hours=hours_ago),
            ),
        )


@pytest.fixture
def admin_data(default_database: sqlite3.Connection) -> Iterator[AdminData]:
    """Seed the default database and point the admin page's repositories at it.

    The Overview opens the settings' database path itself (#197), so it must be this one.
    """

    connection = default_database
    data = AdminData(connection)
    overrides: dict[Callable[..., Any], Callable[..., Any]] = {
        get_library_repository: lambda: data.libraries,
        get_display_repository: lambda: data.displays,
        get_history_repository: lambda: data.history,
        get_database_connection: lambda: connection,  # the display actions write here (AD2b)
    }
    saved = {key: app.dependency_overrides.get(key) for key in overrides}
    app.dependency_overrides.update(overrides)
    yield data
    for key, previous in saved.items():
        if previous is None:
            app.dependency_overrides.pop(key, None)
        else:
            app.dependency_overrides[key] = previous
