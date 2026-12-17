# SPDX-License-Identifier: Apache-2.0
"""Admin Add album page (ADR-0015, AD3a). Synthetic links only; no Apple call is made."""

# ruff: noqa: F811 - the `actions` fixture is imported from the AD2b tests

import hashlib
import io
import logging
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from test_admin_display_actions import (  # the AD2b harness, reused as is
    ADMIN,
    KITCHEN,
    Actions,
    actions,  # noqa: F401 - fixture
)

from conftest import ADMIN_EMAIL
from frameflow.api.admin.routes import (
    DB_BUSY,
    ID_RULE,
    NO_KEY,
    RESTART_TO_SYNC,
    SYNC_DISABLED,
    UNEXPECTED,
)
from frameflow.api.app import app
from frameflow.api.dependencies import AuthConfig, get_auth_config, get_photo_service, get_settings
from frameflow.domain import LocalSource, Photo
from frameflow.services import DisplayImage
from frameflow.storage import LibraryRepository

pytestmark = pytest.mark.unit

HOST = "frame.example.test"
CK_TOKEN = "LINKTOKENSYNTH0123456789abcd"  # noqa: S105 - synthetic
CK_LINK = f"https://photos.icloud.com/shared/album/{CK_TOKEN}"
SS_TOKEN = "B0" + "SYNTHETICTOKEN" * 4 + "SYNTH" + "_" + "SYNTHETICTOKEN"
SS_LINK = f"https://www.icloud.com/sharedalbum/#{SS_TOKEN}"
URL_INPUT = re.compile(r'id="display-url" type="text" value="([^"]+)"')
TOKEN_IN_URL = re.compile(r"\?token=([A-Za-z0-9_-]+)")
LINK_INPUT = re.compile(r"<input[^>]*\bname=\"link\"[^>]*>")


@pytest.fixture(autouse=True)
def no_apple(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Adding an album never fetches: building a provider fails the test."""

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Add album must not reach a provider")

    monkeypatch.setattr("frameflow.services.reference_fetch.reference_provider_factory", refuse)
    monkeypatch.setattr("frameflow.workers.reference_sync.reference_provider_factory", refuse)
    yield
    if hasattr(app.state, "reference_worker_running"):
        del app.state.reference_worker_running


def _add(state: Actions, **overrides: str) -> Any:
    fields = {"library_id": "jones", "name": "Jones Family", "link": CK_LINK, "display_id": "porch"}
    fields.update(overrides)
    return state.post("/admin/albums/new", **fields)


def _token(html: str) -> str:
    url = URL_INPUT.search(html)
    assert url is not None, "no URL on the page"
    match = TOKEN_IN_URL.search(url.group(1))
    assert match is not None
    return match.group(1)


def _audit_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("admin_action:")]


def _audit(library: str, display: str, outcome: str) -> str:
    return (
        f"admin_action: email={ADMIN_EMAIL} action=add_album library_id={library} "
        f"display_id={display} outcome={outcome}"
    )


def _counts(state: Actions) -> tuple[int, int]:
    connection = state.data.connection
    return (
        connection.execute("SELECT COUNT(*) FROM libraries").fetchone()[0],
        connection.execute("SELECT COUNT(*) FROM displays").fetchone()[0],
    )


def _set_limit(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    monkeypatch.setenv("FRAMEFLOW_MAX_REFERENCE_LIBRARIES", str(limit))
    get_settings.cache_clear()


def _no_link(state: Actions, text: str) -> None:
    for secret in (CK_LINK, CK_TOKEN, SS_LINK, SS_TOKEN):
        assert secret not in text


# --- Form ------------------------------------------------------------------------------


def test_form(actions: Actions) -> None:
    response = actions.get("/admin/albums/new")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert 'action="/admin/albums/new"' in response.text
    link = LINK_INPUT.search(response.text)
    assert link is not None
    assert 'type="password"' in link.group(0)
    assert "value=" not in link.group(0)
    assert "The link is encrypted when saved and can never be shown again." in response.text


def test_libraries_page_links_to_add_album(actions: Actions) -> None:
    response = actions.get("/admin/libraries")

    assert '<a class="button" href="/admin/albums/new">Add album</a>' in response.text
    assert "1 of 10 album libraries used" in response.text


@pytest.mark.parametrize("limit", [1, 0])
def test_add_album_disabled_at_the_cap(
    actions: Actions, monkeypatch: pytest.MonkeyPatch, limit: int
) -> None:
    _set_limit(monkeypatch, limit)

    libraries = actions.get("/admin/libraries").text
    form = actions.get("/admin/albums/new").text

    assert 'href="/admin/albums/new"' not in libraries
    assert "disabled" in libraries
    assert f"1 of {limit} album libraries used" in libraries
    assert "Raise FRAMEFLOW_MAX_REFERENCE_LIBRARIES" in form


def test_display_form_without_a_library_links_to_add_album(actions: Actions) -> None:
    actions.data.connection.execute("DELETE FROM displays")
    actions.data.connection.execute("DELETE FROM libraries WHERE id = 'family'")
    actions.data.connection.commit()

    assert 'href="/admin/albums/new"' in actions.get("/admin/displays/new").text


# --- Success ---------------------------------------------------------------------------


class _StubPhotos:
    def __init__(self, path: Path) -> None:
        self.photo = Photo(
            id="hash-1",
            library_id="jones",
            source=LocalSource(path),
            content_hash="hash-1",
            file_size=path.stat().st_size,
            width=10,
            height=10,
            image_format="JPEG",
        )

    def get_next_display_image(self, library_id: str, client_id: str) -> DisplayImage:
        assert library_id == "jones"
        assert self.photo.source_path is not None
        return DisplayImage(photo=self.photo, path=self.photo.source_path)


@pytest.mark.parametrize(
    ("link", "provider", "token"), [(CK_LINK, "ck", CK_TOKEN), (SS_LINK, "ss", SS_TOKEN)]
)
def test_add_album(
    actions: Actions,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    link: str,
    provider: str,
    token: str,
) -> None:
    caplog.set_level(logging.INFO, logger="frameflow")

    response = _add(actions, link=link)

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert (
        "Library jones added. Paste this URL into DAKboard. Photos appear after the first sync."
        in response.text
    )
    display_token = _token(response.text)
    assert display_token not in (KITCHEN, ADMIN)
    library = LibraryRepository(actions.data.connection).get("jones")
    assert library is not None and library.link_token_enc is not None
    assert (library.name, library.provider) == ("Jones Family", provider)
    assert actions.cipher.decrypt("jones", library.link_token_enc) == token
    row = actions.row("porch")
    assert row.library_id == "jones"
    assert row.token_sha256 == hashlib.sha256(display_token.encode()).hexdigest()
    assert actions.cipher.decrypt_display_token("porch", row.token_ciphertext) == display_token
    _no_link(actions, response.text)
    assert _audit_lines(caplog) == [_audit("jones", "porch", "ok")]
    frameflow_lines = [r.getMessage() for r in caplog.records if r.name.startswith("frameflow")]
    assert not [line for line in frameflow_lines if token in line or display_token in line]

    jpeg = tmp_path / "synthetic.jpg"
    buffer = io.BytesIO()
    Image.new("RGB", (10, 10), color=(20, 50, 200)).save(buffer, format="JPEG")
    jpeg.write_bytes(buffer.getvalue())
    app.dependency_overrides[get_auth_config] = lambda: AuthConfig(
        disabled=False, admin_token=ADMIN, display_tokens={"kitchen": KITCHEN}
    )
    app.dependency_overrides[get_photo_service] = lambda: _StubPhotos(jpeg)
    try:
        served = actions.client.get(f"/displays/porch/photo.jpg?token={display_token}")
    finally:
        app.dependency_overrides.pop(get_auth_config, None)
        app.dependency_overrides.pop(get_photo_service, None)
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/jpeg"


def test_sync_note_when_the_worker_is_off(
    actions: Actions, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRAMEFLOW_REFERENCE_SYNC_ENABLED", "true")
    get_settings.cache_clear()
    app.state.reference_worker_running = False

    assert RESTART_TO_SYNC in _add(actions).text


def test_sync_note_when_sync_is_disabled(actions: Actions, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRAMEFLOW_REFERENCE_SYNC_ENABLED", "false")
    get_settings.cache_clear()
    app.state.reference_worker_running = False

    assert SYNC_DISABLED in _add(actions).text


def test_no_sync_note_when_the_worker_runs(actions: Actions) -> None:
    app.state.reference_worker_running = True

    text = _add(actions).text

    assert RESTART_TO_SYNC not in text
    assert SYNC_DISABLED not in text


# --- Refusals --------------------------------------------------------------------------

REFUSALS = [
    pytest.param({"library_id": "Bad_ID"}, "Library id must be", ("-", "porch"), id="bad-slug"),
    pytest.param(
        {"library_id": "default"},
        "The default library already exists and is local.",
        ("default", "porch"),
        id="default",
    ),
    pytest.param(
        {"library_id": "family"},
        "Library &#39;family&#39; already exists.",
        ("family", "porch"),
        id="exists",
    ),
    pytest.param(
        {"name": ""},
        "Name must be 1-100 printable characters.",
        ("jones", "porch"),
        id="name-empty",
    ),
    pytest.param({"name": "x" * 101}, "Name must be 1-100", ("jones", "porch"), id="name-long"),
    pytest.param({"name": "a\tb"}, "Name must be 1-100", ("jones", "porch"), id="name-unprintable"),
    pytest.param({"display_id": "no spaces"}, ID_RULE, ("jones", "-"), id="bad-display"),
    pytest.param(
        {"display_id": "kitchen"},
        "FRAMEFLOW_DISPLAY_TOKENS",
        ("jones", "kitchen"),
        id="display-env",
    ),
    pytest.param(
        {"display_id": "hallway"},
        "already used (displays table)",
        ("jones", "hallway"),
        id="display-table",
    ),
    pytest.param(
        {"link": "https://example.test/album"},
        "Not a supported iCloud shared album link.",
        ("jones", "porch"),
        id="bad-link",
    ),
    pytest.param(
        {"link": f"http://photos.icloud.com/shared/album/{CK_TOKEN}"},
        "Not a supported",
        ("jones", "porch"),
        id="http",
    ),
    pytest.param({"link": f"{CK_LINK}?x=1"}, "Not a supported", ("jones", "porch"), id="query"),
    pytest.param(
        {"link": "https://www.icloud.com/sharedalbum/#"},
        "older iCloud shared album link",
        ("jones", "porch"),
        id="cut-short",
    ),
]


@pytest.mark.parametrize(("fields", "error", "logged"), REFUSALS)
def test_refusals_change_nothing(
    actions: Actions,
    caplog: pytest.LogCaptureFixture,
    fields: dict[str, str],
    error: str,
    logged: tuple[str, str],
) -> None:
    caplog.set_level(logging.INFO, logger="frameflow")
    before = _counts(actions)

    response = _add(actions, **fields)

    assert response.status_code == 400
    assert response.headers["cache-control"] == "no-store"
    assert error in response.text
    assert "?token=" not in response.text
    assert _counts(actions) == before
    _no_link(actions, response.text)
    assert _audit_lines(caplog) == [_audit(*logged, "refused")]


def test_refusal_keeps_entered_values_but_not_the_link(actions: Actions) -> None:
    response = _add(actions, display_id="hallway", name="Jones <Family>")

    assert 'value="jones"' in response.text
    assert 'value="Jones &lt;Family&gt;"' in response.text
    assert 'value="hallway"' in response.text
    link = LINK_INPUT.search(response.text)
    assert link is not None and "value=" not in link.group(0)
    _no_link(actions, response.text)


@pytest.mark.parametrize("limit", [1, 0])
def test_refused_at_the_cap(actions: Actions, monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    _set_limit(monkeypatch, limit)

    response = _add(actions, link="not a link")  # the cap is checked before the link

    assert response.status_code == 400
    assert f"Reference library limit reached (1 of {limit})" in response.text
    assert _counts(actions) == (2, 1)


def test_without_the_key(actions: Actions, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRAMEFLOW_LINK_KEY")
    get_settings.cache_clear()

    response = _add(actions)

    assert response.status_code == 503
    assert NO_KEY in response.text
    assert _counts(actions) == (2, 1)


def test_database_error_stores_nothing(actions: Actions, caplog: pytest.LogCaptureFixture) -> None:
    connection = actions.data.connection
    connection.execute(
        "CREATE TRIGGER fail_display BEFORE INSERT ON displays "
        "BEGIN SELECT RAISE(ABORT, 'forced'); END"
    )
    connection.commit()
    caplog.set_level(logging.INFO, logger="frameflow")

    response = _add(actions)

    assert response.status_code == 503
    assert DB_BUSY in response.text
    assert _counts(actions) == (2, 1)
    assert _audit_lines(caplog) == [_audit("jones", "porch", "error")]


def test_unexpected_error_logs_type_and_frames_only(
    actions: Actions,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*_args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"leak {kwargs['link_text']}")

    monkeypatch.setattr("frameflow.api.admin.routes.add_album", boom)
    caplog.set_level(logging.INFO, logger="frameflow")

    response = _add(actions)

    assert response.status_code == 500
    assert UNEXPECTED in response.text
    assert _counts(actions) == (2, 1)
    failed = [r for r in caplog.records if r.getMessage().startswith("admin_action_failed:")]
    assert len(failed) == 1
    message = failed[0].getMessage()
    assert "action=add_album error=RuntimeError frames=" in message
    assert "routes.py:" in message
    assert failed[0].exc_info is None and failed[0].exc_text is None
    assert CK_LINK not in caplog.text and CK_TOKEN not in caplog.text
    assert _audit_lines(caplog) == [_audit("jones", "porch", "error")]


@pytest.mark.parametrize(
    "csrf", [pytest.param(None, id="missing"), pytest.param("0" * 64, id="wrong")]
)
def test_csrf_failure_changes_nothing(
    actions: Actions, caplog: pytest.LogCaptureFixture, csrf: str | None
) -> None:
    caplog.set_level(logging.INFO, logger="frameflow")
    fields = {"library_id": "jones", "name": "J", "link": CK_LINK, "display_id": "porch"}

    response = actions.post("/admin/albums/new", csrf=csrf, **fields)

    assert response.status_code == 403
    assert "This form expired. Go back and try again." in response.text
    assert 'href="/admin/libraries">Go back' in response.text
    assert _counts(actions) == (2, 1)
    assert _audit_lines(caplog) == []
    _no_link(actions, response.text)
    assert CK_TOKEN not in caplog.text


def test_post_without_access_is_the_access_denial(actions: Actions) -> None:
    response = actions.client.post(
        "/admin/albums/new",
        data={"library_id": "jones", "name": "J", "link": CK_LINK, "display_id": "porch"},
    )

    assert response.status_code == 403
    assert "This form expired" not in response.text
    assert _counts(actions) == (2, 1)
