"""Display and admin token tests (ADR-0011)."""

import io
import logging
import re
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

from frameflow.api.app import app
from frameflow.api.dependencies import (
    AuthConfig,
    get_auth_config,
    get_photo_service,
    get_scan_scheduler,
    get_settings,
)
from frameflow.config import Settings
from frameflow.domain import LocalSource, Photo
from frameflow.services import DisplayImage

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
            if path in OPEN_ROUTES:
                assert response.status_code != 401, f"{method} {path} should be open"
            else:
                assert response.status_code == 401, (
                    f"{method} {path} returned {response.status_code} without a token; "
                    "add an auth dependency or (deliberately) extend OPEN_ROUTES"
                )
                assert response.json() == UNAUTHORIZED_BODY

    assert seen >= OPEN_ROUTES, f"allowlisted routes missing: {OPEN_ROUTES - seen}"
