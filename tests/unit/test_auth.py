"""Display and admin token tests (ADR-0011)."""

import dataclasses
import hashlib
import hmac
import io
import logging
import re
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx2
import pytest
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient
from PIL import Image

from frameflow.api import dependencies
from frameflow.api.app import app
from frameflow.api.dependencies import (
    AuthConfig,
    get_auth_config,
    get_display_repository,
    get_photo_service,
    get_scan_scheduler,
    get_settings,
)
from frameflow.config import Settings
from frameflow.domain import LocalSource, Photo
from frameflow.services import DisplayImage
from frameflow.storage import DisplayRepository, LibraryRepository, initialize_database

pytestmark = pytest.mark.unit

ADMIN = "admin-token-" + "a" * 32
KITCHEN = "kitchen-token-" + "k" * 32
OFFICE = "office-token-" + "o" * 32
UNAUTHORIZED_BODY = {"detail": "Missing or invalid token."}

ADMIN_ROUTES = [
    ("POST", "/sync"),
    ("GET", "/config"),
    ("GET", "/status"),
    ("GET", "/photos"),
    ("GET", "/photos/hash-1/thumbnail"),
    ("GET", "/photos/next?client_id=x"),
]


class StubPhotoService:
    def __init__(self, photo: Photo | None) -> None:
        self._photo = photo

    def list_photos(self, library_id: str) -> list[Photo]:
        return [self._photo] if self._photo else []

    def get_photo_by_id(self, library_id: str, photo_id: str) -> Photo | None:
        return self._photo

    def get_next_photo(self, library_id: str, client_id: str) -> Photo | None:
        return self._photo

    def get_next_display_image(self, library_id: str, client_id: str) -> DisplayImage | None:
        if self._photo is None:
            return None
        assert self._photo.source_path is not None
        return DisplayImage(photo=self._photo, path=self._photo.source_path)


def _photo(tmp_path: Path) -> Photo:
    path = tmp_path / "photo.jpg"
    buffer = io.BytesIO()
    Image.new("RGB", (100, 100), color=(0, 128, 255)).save(buffer, format="JPEG")
    path.write_bytes(buffer.getvalue())
    return Photo(
        id="hash-1",
        library_id="default",
        source=LocalSource(path),
        content_hash="hash-1",
        file_size=path.stat().st_size,
        width=100,
        height=100,
        image_format="JPEG",
        modified_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _enabled() -> AuthConfig:
    return AuthConfig(
        disabled=False, admin_token=ADMIN, display_tokens={"kitchen": KITCHEN, "office": OFFICE}
    )


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    app.dependency_overrides[get_auth_config] = _enabled
    app.dependency_overrides[get_photo_service] = lambda: StubPhotoService(_photo(tmp_path))
    app.dependency_overrides[get_scan_scheduler] = lambda: MagicMock(run_once=lambda: 0)
    app.dependency_overrides[get_settings] = lambda: Settings(photo_library=str(tmp_path))
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def _assert_unauthorized(response: httpx2.Response) -> None:
    assert response.status_code == 401
    assert response.json() == UNAUTHORIZED_BODY
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(("method", "path"), ADMIN_ROUTES)
@pytest.mark.parametrize(
    "auth",
    [
        {},
        {"headers": {"Authorization": "Bearer wrong-" + "x" * 32}},
        {"headers": {"Authorization": f"Bearer {KITCHEN}"}},
        {"headers": {"Authorization": ADMIN}},
        {"params": {"token": ADMIN}},
    ],
    ids=["missing", "wrong", "display-token", "no-bearer-scheme", "query-token"],
)
def test_admin_routes_reject_without_admin_bearer(
    client: TestClient, method: str, path: str, auth: dict[str, Any]
) -> None:
    _assert_unauthorized(client.request(method, path, **auth))


@pytest.mark.parametrize(("method", "path"), ADMIN_ROUTES)
def test_admin_routes_accept_admin_bearer(client: TestClient, method: str, path: str) -> None:
    response = client.request(method, path, headers={"Authorization": f"Bearer {ADMIN}"})

    assert response.status_code != 401


@pytest.mark.usefixtures("default_database")
def test_health_is_open(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize("path", ["/displays/kitchen/photo", "/displays/kitchen/photo.jpg"])
@pytest.mark.parametrize(
    "auth",
    [
        {},
        {"params": {"token": "wrong-" + "x" * 32}},
        {"params": {"token": OFFICE}},
        {"params": {"token": ADMIN}},
        {"headers": {"Authorization": f"Bearer {ADMIN}"}},
        {"params": {"token": ""}},
    ],
    ids=["missing", "wrong", "other-display", "admin-query", "admin-bearer", "empty"],
)
def test_display_route_rejects_bad_tokens(
    client: TestClient, path: str, auth: dict[str, Any]
) -> None:
    _assert_unauthorized(client.get(path, **auth))


def test_unknown_display_id_looks_like_wrong_token(client: TestClient) -> None:
    unknown = client.get("/displays/garage/photo.jpg", params={"token": KITCHEN})
    wrong = client.get("/displays/kitchen/photo.jpg", params={"token": OFFICE})

    _assert_unauthorized(unknown)
    assert unknown.content == wrong.content
    assert dict(unknown.headers) == dict(wrong.headers)


@pytest.mark.parametrize(
    "request_kwargs",
    [
        {"url": "/displays/kitchen/photo", "params": {"token": KITCHEN}},
        {"url": "/displays/kitchen/photo.jpg", "params": {"token": KITCHEN}},
        {"url": "/displays/kitchen/photo.jpg", "headers": {"Authorization": f"Bearer {KITCHEN}"}},
        # ADR-0011 H1 form 2: an unknown parameter so the URL ends in .jpg.
        {"url": f"/displays/kitchen/photo.jpg?token={KITCHEN}&f=.jpg"},
    ],
    ids=["query", "query-jpg", "bearer", "trailing-f-param"],
)
def test_display_route_serves_with_its_token(
    client: TestClient, request_kwargs: dict[str, Any]
) -> None:
    response = client.get(**request_kwargs)

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.content[:3] == b"\xff\xd8\xff"


def test_auth_runs_before_no_photos_503(client: TestClient) -> None:
    app.dependency_overrides[get_photo_service] = lambda: StubPhotoService(None)

    _assert_unauthorized(client.get("/displays/kitchen/photo.jpg"))
    assert client.get("/displays/kitchen/photo.jpg", params={"token": KITCHEN}).status_code == 503


def test_auth_runs_before_photos_next_422(client: TestClient) -> None:
    _assert_unauthorized(client.get("/photos/next"))


def test_display_id_pattern_still_422(client: TestClient) -> None:
    assert client.get("/displays/bad%20id/photo.jpg", params={"token": KITCHEN}).status_code == 422


def test_auth_disabled_leaves_every_route_open(client: TestClient) -> None:
    app.dependency_overrides[get_auth_config] = lambda: AuthConfig(disabled=True)

    assert client.get("/config").status_code == 200
    assert client.get("/displays/anything/photo.jpg").status_code == 200


def test_photos_next_is_deprecated_in_openapi(client: TestClient) -> None:
    operation = client.get("/openapi.json").json()["paths"]["/photos/next"]["get"]

    assert operation["deprecated"] is True


def test_application_logs_never_contain_tokens(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    client.get("/displays/kitchen/photo.jpg", params={"token": KITCHEN})
    client.get("/displays/kitchen/photo.jpg", params={"token": OFFICE})
    client.get("/displays/garage/photo.jpg", params={"token": ADMIN})
    client.get("/status", headers={"Authorization": f"Bearer {ADMIN}"})
    client.get("/status", headers={"Authorization": f"Bearer {KITCHEN}"})
    client.get("/config", params={"token": ADMIN})

    # httpx2 is the test client, not FrameFlow: it logs the full request URL.
    records = [record for record in caplog.records if record.name != "httpx2"]
    assert any(record.name == "frameflow.api.auth" for record in records)
    logged = "\n".join(record.getMessage() for record in records)
    for token in (ADMIN, KITCHEN, OFFICE):
        assert token not in logged


# Routes that are deliberately open (ADR-0011). Anything else must require a token.
OPEN_ROUTES = {"/health", "/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}


def _sample_path(path: str) -> str:
    """Fill every path parameter with a value that passes the display ID pattern."""

    return re.sub(r"\{[^}]+\}", "x", path)


def test_every_route_requires_a_token_except_the_allowlist(client: TestClient) -> None:
    seen: set[str] = set()
    # iter_route_contexts flattens included routers (app.routes holds them as wrappers).
    for route in iter_route_contexts(app.routes):
        path = route.path
        methods = route.methods
        assert isinstance(path, str), f"unexpected route type: {route!r}"
        assert methods, f"route without methods: {path}"
        seen.add(path)
        for method in sorted(methods - {"HEAD", "OPTIONS"}):
            response = client.request(method, _sample_path(path))
            if path == "/admin" or path.startswith("/admin/"):
                # ADR-0015: the admin page has its own check (Access JWT), never a bearer
                # token. Off here, so its normal 404; test_admin_access covers it on.
                assert response.status_code == 404, f"{method} {path} must be 404 when off"
            elif path in OPEN_ROUTES:
                assert response.status_code != 401, f"{method} {path} should be open"
            else:
                assert response.status_code == 401, (
                    f"{method} {path} returned {response.status_code} without a token; "
                    "add an auth dependency or (deliberately) extend OPEN_ROUTES"
                )
                assert response.json() == UNAUTHORIZED_BODY

    assert seen >= OPEN_ROUTES, f"allowlisted routes missing: {OPEN_ROUTES - seen}"


# --- Reference-library displays: env + table tokens (ADR-0014, RM4b) -------------------

SMITHS = "smiths-display-token-" + "s" * 32
JONES = "jones-display-token-" + "j" * 32
WRONG = "wrong-display-token-" + "w" * 32
_ENABLED = _enabled()


def _hex(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class LibraryRecordingService(StubPhotoService):
    """Serves one photo whose ID names the library it was asked for."""

    def __init__(self, photo: Photo) -> None:
        super().__init__(photo)
        self.libraries: list[str] = []

    def get_next_display_image(self, library_id: str, client_id: str) -> DisplayImage | None:
        self.libraries.append(library_id)
        assert self._photo is not None and self._photo.source_path is not None
        photo = dataclasses.replace(self._photo, id=f"{library_id}-photo")
        return DisplayImage(photo=photo, path=self._photo.source_path)


@dataclasses.dataclass
class TableAuth:
    client: TestClient
    connection: sqlite3.Connection
    displays: DisplayRepository
    service: LibraryRecordingService


def _table_auth(tmp_path: Path, auth: AuthConfig) -> Iterator[TableAuth]:
    connection = initialize_database(tmp_path / "auth.db")
    for slug in ("smiths", "jones"):
        connection.execute(
            "INSERT INTO libraries (id, name, provider) VALUES (?, ?, 'ck')", (slug, slug)
        )
    connection.commit()
    displays = DisplayRepository(connection)
    displays.add("smiths-kitchen", "smiths", _hex(SMITHS))
    displays.add("jones-hall", "jones", _hex(JONES))
    service = LibraryRecordingService(_photo(tmp_path))
    app.dependency_overrides[get_auth_config] = lambda: auth
    app.dependency_overrides[get_display_repository] = lambda: displays
    app.dependency_overrides[get_photo_service] = lambda: service
    app.dependency_overrides[get_settings] = lambda: Settings(photo_library=str(tmp_path))
    try:
        yield TableAuth(TestClient(app), connection, displays, service)
    finally:
        app.dependency_overrides.clear()
        connection.close()


@pytest.fixture
def table(tmp_path: Path) -> Iterator[TableAuth]:
    yield from _table_auth(tmp_path, _ENABLED)


def _photo_for(client: TestClient, display_id: str, token: str | None) -> httpx2.Response:
    params = {} if token is None else {"token": token}
    return client.get(f"/displays/{display_id}/photo.jpg", params=params)


def test_table_tokens_serve_their_own_library(table: TableAuth) -> None:
    """R11: each table display rotates the library it was added for."""

    smiths = _photo_for(table.client, "smiths-kitchen", SMITHS)
    jones = _photo_for(table.client, "jones-hall", JONES)
    kitchen = _photo_for(table.client, "kitchen", KITCHEN)

    assert smiths.status_code == 200
    assert smiths.headers["x-photo-id"] == "smiths-photo"
    assert jones.status_code == 200
    assert jones.headers["x-photo-id"] == "jones-photo"
    assert kitchen.headers["x-photo-id"] == "default-photo"
    assert table.service.libraries == ["smiths", "jones", "default"]


@pytest.mark.parametrize(
    ("display_id", "token"),
    [
        pytest.param("nobody", KITCHEN, id="unknown-display"),
        pytest.param("smiths-kitchen", WRONG, id="wrong-token"),
        pytest.param("smiths-kitchen", JONES, id="another-table-displays-token"),
        pytest.param("smiths-kitchen", KITCHEN, id="env-token-on-table-display"),
        pytest.param("kitchen", SMITHS, id="table-token-on-env-display"),
        pytest.param("smiths-kitchen", None, id="missing-token"),
    ],
)
def test_display_failures_are_uniform(
    table: TableAuth, caplog: pytest.LogCaptureFixture, display_id: str, token: str | None
) -> None:
    """R12 and B5: one status, body, header set and log line, and no token in any log."""

    caplog.set_level(logging.WARNING, logger="frameflow.api.auth")

    response = _photo_for(table.client, display_id, token)

    _assert_unauthorized(response)
    messages = [r.getMessage() for r in caplog.records if r.name == "frameflow.api.auth"]
    assert messages == [f"auth_failed: scope=display display_id={display_id} client_ip=testclient"]
    assert table.service.libraries == []
    for secret in (KITCHEN, OFFICE, SMITHS, JONES, WRONG, _hex(SMITHS), _hex(JONES)):
        assert secret not in caplog.text


def test_table_display_added_or_removed_while_running(table: TableAuth) -> None:
    """A13: no restart is needed; a removed token fails on the next request."""

    token = "added-later-token-" + "a" * 32
    assert _photo_for(table.client, "smiths-hall", token).status_code == 401

    table.displays.add("smiths-hall", "smiths", _hex(token))
    assert _photo_for(table.client, "smiths-hall", token).status_code == 200

    assert table.displays.remove("smiths-hall")
    _assert_unauthorized(_photo_for(table.client, "smiths-hall", token))


@pytest.mark.parametrize(
    ("display_id", "token", "status"),
    [
        pytest.param("kitchen", KITCHEN, 200, id="env"),
        pytest.param("smiths-kitchen", SMITHS, 200, id="table"),
        pytest.param("nobody", KITCHEN, 401, id="unknown"),
    ],
)
def test_display_auth_does_the_same_work_on_every_path(
    table: TableAuth, monkeypatch: pytest.MonkeyPatch, display_id: str, token: str, status: int
) -> None:
    """A14: one lookup, one hash and one constant-time compare per request."""

    calls = {"get": 0, "digest": 0, "compare": 0}
    real_get = DisplayRepository.get
    real_digest = dependencies._digest
    real_compare = hmac.compare_digest

    def get(self: DisplayRepository, key: str) -> Any:
        calls["get"] += 1
        return real_get(self, key)

    def digest(value: str) -> bytes:
        calls["digest"] += 1
        return real_digest(value)

    def compare(a: Any, b: Any) -> bool:
        calls["compare"] += 1
        return real_compare(a, b)

    monkeypatch.setattr(DisplayRepository, "get", get)
    monkeypatch.setattr(dependencies, "_digest", digest)
    monkeypatch.setattr("frameflow.api.dependencies.hmac.compare_digest", compare)

    response = _photo_for(table.client, display_id, token)

    assert response.status_code == status
    assert calls == {"get": 1, "digest": 1, "compare": 1}


def test_library_remove_cascades_its_displays(table: TableAuth) -> None:
    """A16: removing a library removes its displays; their tokens fail on the next request."""

    assert _photo_for(table.client, "smiths-kitchen", SMITHS).status_code == 200

    counts = LibraryRepository(table.connection).remove_with_data("smiths")

    assert counts is not None and counts.displays == 1
    _assert_unauthorized(_photo_for(table.client, "smiths-kitchen", SMITHS))
    assert _photo_for(table.client, "jones-hall", JONES).status_code == 200


def test_auth_disabled_resolves_libraries(tmp_path: Path) -> None:
    """B2: with auth off, a table display keeps its library; env and unknown get default."""

    auth = AuthConfig(disabled=True, display_tokens={"kitchen": KITCHEN})
    for state in _table_auth(tmp_path, auth):
        for display_id in ("smiths-kitchen", "kitchen", "nobody"):
            assert _photo_for(state.client, display_id, None).status_code == 200
        assert state.service.libraries == ["smiths", "default", "default"]


class _BusyDisplays:
    def get(self, display_id: str) -> None:
        raise sqlite3.OperationalError("database is locked")


@pytest.mark.parametrize(
    ("display_id", "token"), [("kitchen", KITCHEN), ("smiths-kitchen", SMITHS)]
)
def test_busy_lookup_is_503_never_401(
    table: TableAuth, caplog: pytest.LogCaptureFixture, display_id: str, token: str
) -> None:
    """B3: a busy database tells the screen to retry, never that its token is bad."""

    app.dependency_overrides[get_display_repository] = _BusyDisplays
    caplog.set_level(logging.WARNING, logger="frameflow.api.auth")

    response = _photo_for(table.client, display_id, token)

    assert response.status_code == 503
    assert response.json() == {"detail": "Service temporarily unavailable."}
    assert response.headers["retry-after"] == "5"
    assert response.headers["cache-control"] == "no-store"
    assert f"auth_lookup_unavailable: display_id={display_id}" in caplog.text
    assert "auth_failed" not in caplog.text
    assert token not in caplog.text
    assert table.service.libraries == []
