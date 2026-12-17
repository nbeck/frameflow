# SPDX-License-Identifier: Apache-2.0
"""Admin display actions: Show URL, Make a new URL, Add and Remove (ADR-0015, AD2b)."""

import base64
import hashlib
import io
import logging
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import SecretStr

from conftest import ADMIN_EMAIL, ADMIN_TABLE_TOKEN, AdminData, AdminPage
from frameflow.api.admin import security
from frameflow.api.admin.routes import (
    CHOOSE_LIBRARY,
    DB_BUSY,
    ID_RULE,
    MISMATCH,
    NO_KEY,
    NOT_STORED,
    PLACEHOLDER_BASE,
    UNREADABLE,
)
from frameflow.api.app import app, log_admin_page
from frameflow.api.dependencies import (
    AuthConfig,
    get_auth_config,
    get_photo_service,
    get_settings,
)
from frameflow.config import Settings, public_base_url, public_base_url_malformed
from frameflow.domain import LocalSource, Photo
from frameflow.security.link_crypto import cipher_from_key
from frameflow.services import DisplayImage
from frameflow.services.photo_service import _rotation_lock, write_lock
from frameflow.storage import DEFAULT_LIBRARY_ID, DisplayRepository

pytestmark = pytest.mark.unit

LINK_KEY = base64.b64encode(b"ADMINKEY" * 4).decode()
SUB = "subject-1234"
HOST = "frame.example.test"
URL_INPUT = re.compile(r'id="display-url" type="text" value="([^"]+)"')
TOKEN_IN_URL = re.compile(r"\?token=([A-Za-z0-9_-]+)")
KITCHEN = "kitchen-env-token-" + "k" * 32
ADMIN = "admin-token-" + "a" * 32


def _clear() -> None:
    get_settings.cache_clear()
    get_auth_config.cache_clear()


class Actions:
    def __init__(self, page: AdminPage, data: AdminData) -> None:
        self.page = page
        self.data = data
        self.client = TestClient(app, base_url=f"https://{HOST}", follow_redirects=False)
        self.cipher = cipher_from_key(SecretStr(LINK_KEY))

    def get(self, path: str) -> Any:
        return self.client.get(path, headers=self.page.headers())

    def post(self, path: str, csrf: str | None = "valid", **fields: str) -> Any:
        form = dict(fields)
        if csrf == "valid":
            form["csrf"] = security.csrf_token(SUB)
        elif csrf is not None:
            form["csrf"] = csrf
        return self.client.post(path, data=form, headers=self.page.headers())

    def store(self, display_id: str, blob: str | None) -> None:
        self.data.connection.execute(
            "UPDATE displays SET token_ciphertext = ? WHERE display_id = ?", (blob, display_id)
        )
        self.data.connection.commit()

    def row(self, display_id: str) -> Any:
        return self.data.displays.get(display_id)


@pytest.fixture
def actions(
    admin_page: AdminPage, admin_data: AdminData, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Actions]:
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY", LINK_KEY)
    monkeypatch.setenv("FRAMEFLOW_DISPLAY_TOKENS", f"kitchen={KITCHEN}")
    monkeypatch.delenv("FRAMEFLOW_PUBLIC_BASE_URL", raising=False)
    _clear()
    state = Actions(admin_page, admin_data)
    state.store("hallway", state.cipher.encrypt_display_token("hallway", ADMIN_TABLE_TOKEN))
    yield state
    _clear()


def _url(html: str) -> str:
    match = URL_INPUT.search(html)
    assert match is not None, "no URL on the page"
    return match.group(1)


def _token(html: str) -> str:
    match = TOKEN_IN_URL.search(_url(html))
    assert match is not None
    return match.group(1)


def _audit_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("admin_action:")]


def _audit(action: str, library: str, display: str, outcome: str) -> str:
    return (
        f"admin_action: email={ADMIN_EMAIL} action={action} library_id={library} "
        f"display_id={display} outcome={outcome}"
    )


# --- CSRF (Q6) ------------------------------------------------------------------------

POSTS = [
    ("/admin/displays/hallway/url", {}),
    ("/admin/displays/hallway/new-url", {}),
    ("/admin/displays/hallway/remove", {"confirm": "hallway"}),
    ("/admin/displays/new", {"display_id": "porch", "library_id": "family"}),
]


@pytest.mark.parametrize(("path", "fields"), POSTS)
@pytest.mark.parametrize(
    "csrf",
    [
        pytest.param(None, id="missing"),
        pytest.param("0" * 64, id="wrong"),
        pytest.param(security.csrf_token("someone-else"), id="other-subject"),
    ],
)
def test_post_without_a_valid_csrf_token_changes_nothing(
    actions: Actions,
    caplog: pytest.LogCaptureFixture,
    path: str,
    fields: dict[str, str],
    csrf: str | None,
) -> None:
    before = actions.row("hallway")
    caplog.set_level(logging.INFO, logger="frameflow.api.admin")

    response = actions.post(path, csrf=csrf, **fields)

    assert response.status_code == 403
    assert "This form expired. Go back and try again." in response.text
    assert ADMIN_TABLE_TOKEN not in response.text
    assert "?token=" not in response.text
    assert actions.row("hallway") == before
    assert actions.row("porch") is None
    assert f"admin_csrf_failed: path={path}" in caplog.text
    assert _audit_lines(caplog) == []
    if csrf is not None:
        assert csrf not in caplog.text


def test_form_expired_page_links_back_to_the_display(actions: Actions) -> None:
    response = actions.post("/admin/displays/hallway/new-url", csrf=None)

    assert 'href="/admin/displays/hallway">Go back' in response.text


def test_post_without_access_is_the_access_denial(actions: Actions) -> None:
    response = actions.client.post(
        "/admin/displays/hallway/url", data={"csrf": security.csrf_token(SUB)}
    )

    assert response.status_code == 403
    assert "This form expired" not in response.text


def test_show_url_is_post_only(actions: Actions) -> None:
    assert actions.get("/admin/displays/hallway/url").status_code == 405


# --- Show URL --------------------------------------------------------------------------


def test_show_url_built_from_the_page_address(
    actions: Actions, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="frameflow.api.admin")

    response = actions.post("/admin/displays/hallway/url")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert _url(response.text) == (
        f"https://{HOST}/displays/hallway/photo.jpg?token={ADMIN_TABLE_TOKEN}"
    )
    assert "Set FRAMEFLOW_PUBLIC_BASE_URL to fix it." in response.text
    assert 'data-copy="display-url" hidden>Copy</button>' in response.text
    assert "Where to paste it" in response.text
    assert _audit_lines(caplog) == [_audit("show_url", "family", "hallway", "ok")]
    assert ADMIN_TABLE_TOKEN not in caplog.text


def test_show_url_uses_the_public_base_url(
    actions: Actions, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRAMEFLOW_PUBLIC_BASE_URL", "https://frame.example.test:8443/")
    get_settings.cache_clear()

    response = actions.post("/admin/displays/hallway/url")

    assert _url(response.text).startswith("https://frame.example.test:8443/displays/hallway/")
    assert "Set FRAMEFLOW_PUBLIC_BASE_URL" not in response.text


def test_show_url_with_an_odd_host_uses_the_placeholder(actions: Actions) -> None:
    form = {"csrf": security.csrf_token(SUB)}
    headers = {**actions.page.headers(), "host": "evil.example.test/x?y"}

    response = actions.client.post("/admin/displays/hallway/url", data=form, headers=headers)

    assert response.status_code == 200
    # Jinja escapes < and > inside the value attribute.
    assert _url(response.text).startswith("https://&lt;your-host&gt;/displays/hallway/")
    assert PLACEHOLDER_BASE == "https://<your-host>"


def test_show_url_when_none_is_stored(actions: Actions, caplog: pytest.LogCaptureFixture) -> None:
    actions.store("hallway", None)
    caplog.set_level(logging.INFO, logger="frameflow.api.admin")

    response = actions.post("/admin/displays/hallway/url")

    assert response.status_code == 409
    assert NOT_STORED in response.text
    assert _audit_lines(caplog) == [_audit("show_url", "family", "hallway", "refused")]


def test_show_url_when_the_blob_cannot_be_read(
    actions: Actions, caplog: pytest.LogCaptureFixture
) -> None:
    # A blob copied from another display: the AAD does not match.
    actions.store("hallway", actions.cipher.encrypt_display_token("porch", ADMIN_TABLE_TOKEN))
    caplog.set_level(logging.INFO, logger="frameflow.api.admin")

    response = actions.post("/admin/displays/hallway/url")

    assert response.status_code == 409
    assert UNREADABLE in response.text
    assert "?token=" not in response.text
    assert _audit_lines(caplog) == [_audit("show_url", "family", "hallway", "error")]


@pytest.mark.parametrize(
    ("path", "fields"),
    [
        ("/admin/displays/hallway/url", {}),
        ("/admin/displays/hallway/new-url", {}),
        ("/admin/displays/new", {"display_id": "porch", "library_id": "family"}),
    ],
)
def test_actions_that_need_the_key_refuse_without_it(
    actions: Actions, monkeypatch: pytest.MonkeyPatch, path: str, fields: dict[str, str]
) -> None:
    before = actions.row("hallway")
    monkeypatch.delenv("FRAMEFLOW_LINK_KEY")
    get_settings.cache_clear()

    response = actions.post(path, **fields)

    assert response.status_code == 503
    assert NO_KEY in response.text
    assert actions.row("hallway") == before
    assert actions.row("porch") is None


# --- Make a new URL --------------------------------------------------------------------


def test_new_url_confirm_page(actions: Actions) -> None:
    response = actions.get("/admin/displays/hallway/new-url")

    assert response.status_code == 200
    assert "The current URL stops working right away" in response.text
    assert 'action="/admin/displays/hallway/new-url"' in response.text
    assert "The current URL is not stored" not in response.text


def test_new_url_confirm_page_when_no_url_is_stored(actions: Actions) -> None:
    """Q8: the confirm page says the current URL is not stored."""

    actions.store("hallway", None)

    response = actions.get("/admin/displays/hallway/new-url")

    assert "The current URL is not stored, so update DAKboard with the new one." in response.text


class _StubPhotos:
    def __init__(self, path: Path) -> None:
        self.photo = Photo(
            id="hash-1",
            library_id="family",
            source=LocalSource(path),
            content_hash="hash-1",
            file_size=path.stat().st_size,
            width=10,
            height=10,
            image_format="JPEG",
        )

    def get_next_display_image(self, library_id: str, client_id: str) -> DisplayImage:
        return DisplayImage(photo=self.photo, path=path_of(self.photo))


def path_of(photo: Photo) -> Path:
    assert photo.source_path is not None
    return photo.source_path


def test_new_url_replaces_the_token(
    actions: Actions, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    jpeg = tmp_path / "synthetic.jpg"
    buffer = io.BytesIO()
    Image.new("RGB", (10, 10), color=(200, 50, 50)).save(buffer, format="JPEG")
    jpeg.write_bytes(buffer.getvalue())
    app.dependency_overrides[get_auth_config] = lambda: AuthConfig(
        disabled=False, admin_token=ADMIN, display_tokens={"kitchen": KITCHEN}
    )
    app.dependency_overrides[get_photo_service] = lambda: _StubPhotos(jpeg)
    caplog.set_level(logging.INFO, logger="frameflow.api.admin")
    try:
        response = actions.post("/admin/displays/hallway/new-url")
        assert response.status_code == 200
        assert "The old URL has stopped working. Paste this one into DAKboard." in response.text
        token = _token(response.text)
        assert token not in (ADMIN_TABLE_TOKEN, KITCHEN, ADMIN)
        row = actions.row("hallway")
        assert row.token_sha256 == hashlib.sha256(token.encode()).hexdigest()
        assert actions.cipher.decrypt_display_token("hallway", row.token_ciphertext) == token

        old = actions.client.get(f"/displays/hallway/photo.jpg?token={ADMIN_TABLE_TOKEN}")
        new = actions.client.get(f"/displays/hallway/photo.jpg?token={token}")
        assert old.status_code == 401
        assert new.status_code == 200
        assert new.headers["content-type"] == "image/jpeg"
    finally:
        app.dependency_overrides.pop(get_auth_config, None)
        app.dependency_overrides.pop(get_photo_service, None)
    assert _audit_lines(caplog) == [_audit("new_url", "family", "hallway", "ok")]
    # The test client logs its own request URLs; only FrameFlow's lines are checked.
    assert not [
        r for r in caplog.records if r.name.startswith("frameflow") and token in r.getMessage()
    ]


def test_new_url_when_none_was_stored_stores_one(actions: Actions) -> None:
    actions.store("hallway", None)

    token = _token(actions.post("/admin/displays/hallway/new-url").text)

    assert actions.row("hallway").url_stored
    assert _token(actions.post("/admin/displays/hallway/url").text) == token


def test_new_url_holds_the_write_lock(actions: Actions, monkeypatch: pytest.MonkeyPatch) -> None:
    """Q5: the page write takes the same lock as rotation and the CLI-free writers."""

    assert write_lock is _rotation_lock
    seen: list[bool] = []
    real = DisplayRepository.replace_token

    def replace(self: DisplayRepository, *args: Any) -> bool:
        seen.append(_rotation_lock.locked())
        return real(self, *args)

    monkeypatch.setattr(DisplayRepository, "replace_token", replace)

    assert actions.post("/admin/displays/hallway/new-url").status_code == 200
    assert seen == [True]
    assert not _rotation_lock.locked()


def test_new_url_for_a_display_removed_meanwhile(
    actions: Actions, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(DisplayRepository, "replace_token", lambda *_args: False)
    caplog.set_level(logging.INFO, logger="frameflow.api.admin")

    response = actions.post("/admin/displays/hallway/new-url")

    assert response.status_code == 404
    assert "?token=" not in response.text
    assert _audit_lines(caplog) == [_audit("new_url", "-", "hallway", "not_found")]


def test_new_url_when_the_database_is_busy(
    actions: Actions, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    before = actions.row("hallway")

    def busy(*_args: Any) -> bool:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(DisplayRepository, "replace_token", busy)
    caplog.set_level(logging.INFO, logger="frameflow.api.admin")

    response = actions.post("/admin/displays/hallway/new-url")

    assert response.status_code == 503
    assert DB_BUSY in response.text
    assert "?token=" not in response.text
    assert actions.row("hallway") == before
    assert _audit_lines(caplog) == [_audit("new_url", "family", "hallway", "error")]


# --- Add display -----------------------------------------------------------------------


def test_add_form_lists_reference_libraries_only(actions: Actions) -> None:
    response = actions.get("/admin/displays/new")

    assert response.status_code == 200
    assert '<option value="family"' in response.text
    assert f'<option value="{DEFAULT_LIBRARY_ID}"' not in response.text
    assert 'action="/admin/displays/new"' in response.text


def test_add_form_without_a_reference_library(actions: Actions) -> None:
    actions.data.connection.execute("DELETE FROM displays")
    actions.data.connection.execute("DELETE FROM libraries WHERE id = 'family'")
    actions.data.connection.commit()

    response = actions.get("/admin/displays/new")

    assert "No iCloud album library yet." in response.text
    assert "<form" not in response.text


def test_add_display(actions: Actions, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="frameflow.api.admin")

    response = actions.post("/admin/displays/new", display_id="porch", library_id="family")

    assert response.status_code == 200
    assert "Display porch added. Paste this URL into DAKboard." in response.text
    token = _token(response.text)
    assert _url(response.text) == f"https://{HOST}/displays/porch/photo.jpg?token={token}"
    row = actions.row("porch")
    assert row.library_id == "family"
    assert row.token_sha256 == hashlib.sha256(token.encode()).hexdigest()
    assert actions.cipher.decrypt_display_token("porch", row.token_ciphertext) == token
    assert _audit_lines(caplog) == [_audit("add_display", "family", "porch", "ok")]
    assert token not in caplog.text


@pytest.mark.parametrize(
    ("display_id", "library_id", "error", "logged"),
    [
        pytest.param("", "family", ID_RULE, ("family", "-"), id="empty-id"),
        pytest.param("a" * 65, "family", ID_RULE, ("family", "-"), id="long-id"),
        pytest.param("new url", "family", ID_RULE, ("family", "-"), id="space"),
        pytest.param("<b>x</b>", "family", ID_RULE, ("family", "-"), id="markup"),
        pytest.param("porch", DEFAULT_LIBRARY_ID, CHOOSE_LIBRARY, ("-", "porch"), id="default"),
        pytest.param("porch", "nobody", CHOOSE_LIBRARY, ("-", "porch"), id="unknown-library"),
        pytest.param(
            "kitchen",
            "family",
            "Display_id 'kitchen' is already used (FRAMEFLOW_DISPLAY_TOKENS).",
            ("family", "kitchen"),
            id="env-collision",
        ),
        pytest.param(
            "hallway",
            "family",
            "Display_id 'hallway' is already used (displays table).",
            ("family", "hallway"),
            id="table-collision",
        ),
    ],
)
def test_add_display_refusals(
    actions: Actions,
    caplog: pytest.LogCaptureFixture,
    display_id: str,
    library_id: str,
    error: str,
    logged: tuple[str, str],
) -> None:
    before = actions.data.displays.list()
    caplog.set_level(logging.INFO, logger="frameflow.api.admin")

    response = actions.post("/admin/displays/new", display_id=display_id, library_id=library_id)

    assert response.status_code == 400
    assert error.replace("'", "&#39;") in response.text
    assert "?token=" not in response.text
    assert "<b>x</b>" not in response.text
    assert actions.data.displays.list() == before
    assert _audit_lines(caplog) == [_audit("add_display", *logged, "refused")]


# --- Remove display --------------------------------------------------------------------


def test_remove_confirm_page(actions: Actions) -> None:
    response = actions.get("/admin/displays/hallway/remove")

    assert response.status_code == 200
    assert "Type the display ID to confirm." in response.text


def test_remove_with_the_wrong_id_removes_nothing(
    actions: Actions, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="frameflow.api.admin")

    response = actions.post("/admin/displays/hallway/remove", confirm="Hallway")

    assert response.status_code == 400
    assert MISMATCH in response.text
    assert actions.row("hallway") is not None
    assert _audit_lines(caplog) == [_audit("remove_display", "family", "hallway", "refused")]


def test_remove_display(actions: Actions, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="frameflow.api.admin")

    response = actions.post("/admin/displays/hallway/remove", confirm=" hallway ")

    assert response.status_code == 303
    assert response.headers["location"] == "/admin/displays?removed=hallway"
    assert actions.row("hallway") is None
    assert _audit_lines(caplog) == [_audit("remove_display", "family", "hallway", "ok")]
    page = actions.get(response.headers["location"])
    assert "Display hallway removed. Its URL no longer works." in page.text
    assert "/admin/displays/hallway" not in page.text


def test_removed_notice_ignores_a_malformed_id(actions: Actions) -> None:
    page = actions.get("/admin/displays?removed=%3Cb%3Ex%3C%2Fb%3E")

    assert page.status_code == 200
    assert "removed. Its URL no longer works." not in page.text


def test_remove_for_a_display_removed_meanwhile(
    actions: Actions, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(DisplayRepository, "remove", lambda *_args: False)

    response = actions.post("/admin/displays/hallway/remove", confirm="hallway")

    assert response.status_code == 404


# --- Env, unknown and malformed displays ------------------------------------------------

ACTION_REQUESTS = [
    ("POST", "url", {}),
    ("GET", "new-url", {}),
    ("POST", "new-url", {}),
    ("GET", "remove", {}),
    ("POST", "remove", {"confirm": "{id}"}),
]


@pytest.mark.parametrize("display_id", ["kitchen", "nobody", "bad.id"])
@pytest.mark.parametrize(("method", "action", "fields"), ACTION_REQUESTS)
def test_actions_are_404_for_env_unknown_and_malformed_displays(
    actions: Actions,
    caplog: pytest.LogCaptureFixture,
    display_id: str,
    method: str,
    action: str,
    fields: dict[str, str],
) -> None:
    before = actions.data.displays.list()
    caplog.set_level(logging.INFO, logger="frameflow.api.admin")
    path = f"/admin/displays/{display_id}/{action}"

    if method == "GET":
        response = actions.get(path)
    else:
        filled = {name: value.format(id=display_id) for name, value in fields.items()}
        response = actions.post(path, **filled)

    assert response.status_code == 404
    assert actions.data.displays.list() == before
    lines = _audit_lines(caplog)
    if method == "POST":
        shown = "-" if display_id == "bad.id" else display_id
        assert len(lines) == 1
        assert lines[0].endswith(f"library_id=- display_id={shown} outcome=not_found")
    else:
        assert lines == []


def test_display_page_shows_actions_for_table_displays_only(actions: Actions) -> None:
    table = actions.get("/admin/displays/hallway").text
    env = actions.get("/admin/displays/kitchen").text

    assert 'action="/admin/displays/hallway/url"' in table
    assert ADMIN_TABLE_TOKEN not in table and "?token=" not in table  # GET never shows it
    assert 'href="/admin/displays/hallway/new-url"' in table
    assert 'href="/admin/displays/hallway/remove"' in table
    assert "Set in frameflow.env; change it there." in env
    assert "/admin/displays/kitchen/" not in env


def test_display_page_without_a_stored_url(actions: Actions) -> None:
    actions.store("hallway", None)

    html = actions.get("/admin/displays/hallway").text

    assert NOT_STORED in html
    assert 'action="/admin/displays/hallway/url"' not in html


def test_display_list_has_add_display(actions: Actions) -> None:
    assert 'href="/admin/displays/new">Add display' in actions.get("/admin/displays").text


# --- FRAMEFLOW_PUBLIC_BASE_URL (Q2) ------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("", None),
        ("https://frame.example.test", "https://frame.example.test"),
        ("https://frame.example.test/", "https://frame.example.test"),
        ("  https://frame.example.test:8443  ", "https://frame.example.test:8443"),
        ("https://[::1]:8443", "https://[::1]:8443"),
        ("http://frame.example.test", None),
        ("frame.example.test", None),
        ("https://frame.example.test/frame", None),
        ("https://frame.example.test/?a=b", None),
        ("https://frame.example.test#x", None),
        ("https://user:pw@frame.example.test", None),
        ("https://frame.example.test:99999", None),
        ("https://", None),
    ],
)
def test_public_base_url(value: str | None, expected: str | None) -> None:
    settings = Settings(public_base_url=value)

    assert public_base_url(settings) == expected
    assert public_base_url_malformed(settings) == (bool((value or "").strip()) and not expected)


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        (None, "not set"),
        ("https://frame.example.test", "https://frame.example.test"),
        ("http://frame.example.test", "invalid (ignored)"),
    ],
)
def test_settings_page_shows_the_public_base_url(
    actions: Actions, monkeypatch: pytest.MonkeyPatch, value: str | None, shown: str
) -> None:
    if value is not None:
        monkeypatch.setenv("FRAMEFLOW_PUBLIC_BASE_URL", value)
    get_settings.cache_clear()

    html = actions.get("/admin/settings").text

    assert "Public base URL" in html
    assert "FRAMEFLOW_PUBLIC_BASE_URL" in html
    assert shown in html
    if value is not None and shown != value:
        assert value not in html


def test_startup_warns_about_a_malformed_public_base_url(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    value = "http://secret-host.example.test/path"
    monkeypatch.setenv("FRAMEFLOW_PUBLIC_BASE_URL", value)
    get_settings.cache_clear()
    caplog.set_level(logging.INFO)

    log_admin_page(get_settings())

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "FRAMEFLOW_PUBLIC_BASE_URL must be https://<host>" in r.getMessage() for r in warnings
    )
    assert "secret-host" not in caplog.text
    get_settings.cache_clear()
